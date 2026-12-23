"""The build team's question relay: agents ask, the main session answers.

A coder or judge launched with a relay gets its own msg dir (its ask_main tool
plants a question record there) and its own inbox, both under
<root>/agents/<name>/. This module is the until-done loop's relay shrunk to the
team's shape: one daemon thread polls every registered agent's msg dir every
RELAY_POLL seconds and hands each question record to asks.admit_question -- the
run's asks dir is <root>/asks, and its admitted count in asks/questions.json is
shared by the whole team, so the cap applies to the run, not the agent. A
refused question comes back to its asker as the notice in that agent's inbox,
and every question, admitted or refused, is recorded in `questions` for the
report. Answers need no relay work: --send <run id>/<agent> lands a note in
the same inbox that drain() empties into the agent's next prompt.
"""
from __future__ import annotations

import os
import threading

from lib import asks, leftovers, msgdir, notes, supervisor

RELAY_POLL = 1.0                 # seconds between two passes over the msg dirs

# The refusal an asker hears when the relay drops its question for want of a
# listener or of room: the very words the until-done relay's _relay_pass uses.
NOTICE = ("your question was not sent (%s); decide yourself and say what you "
          "assumed.")


class TeamRelay:
    """One team run's msg dirs, its polling thread, and the questions it saw."""

    def __init__(self, root: str, run_id: str):
        self.root = str(root)
        self.run_id = str(run_id)
        self.questions = []               # {"asker", "text", "admitted", "why"}
        self._names = []                  # agents registered, in add order
        self._envs = {}                   # name -> its msg env (one dict forever)
        self._thread = None
        self._stop_event = None
        self._lock = threading.Lock()
        asks.init_asks_only(self.root)    # the run holds asks from its first moment

    # -------------------------------------------------------------------- dirs
    def _agent_dir(self, name):
        return os.path.join(self.root, "agents", name)

    def inbox(self, name):
        """The agent's inbox: where --send notes and refusal notices wait for it."""
        return os.path.join(self._agent_dir(name), "inbox")

    def msg_dir(self, name):
        """The agent's msg dir: where its ask_main tool plants question records."""
        return os.path.join(self._agent_dir(name), "msg")

    def add_agent(self, name: str) -> dict:
        """Make the agent's inbox and msg dirs (the until-done helpers build both)
        and return the env its launch exports for the msg tools. Idempotent: the
        second call hands back the same dict the first built."""
        with self._lock:
            env = self._envs.get(name)
            if env is not None:
                return env
        notes.init_inbox(self.inbox(name))
        msgdir.init_msgdir(self.msg_dir(name))
        env = {"QWEN_MSG_DIR": self.msg_dir(name),
               "QWEN_MSG_SELF": "%s/%s" % (self.run_id, name),
               "QWEN_MSG_TOOLS": "reply,ask_main",
               "QWEN_ASKS_DIR": os.path.join(self.root, asks.ASKS_DIR)}
        with self._lock:
            if name not in self._names:
                self._names.append(name)
            self._envs[name] = env
            return self._envs[name]

    def drain(self, name: str) -> str:
        """The agent's queued notes as the block its next prompt carries ("" when
        the inbox holds nothing)."""
        return supervisor._drain_inbox(self.inbox(name), "team prompt",
                                       self.msg_dir(name))

    # ------------------------------------------------------------------- relay
    def poll_once(self) -> None:
        """One pass over every agent's msg dir, taken the way the until-done
        relay's pass is: each queued record comes out, questions are admitted for
        the main session and any other kind is simply taken. A drop for the run
        cap or a dead listener answers the asker in its own inbox; every question
        lands in `questions` either way. Errors are per record: one broken file
        never costs the rest of the pass."""
        with self._lock:
            names = list(self._names)
        for name in names:
            msg_dir = self.msg_dir(name)
            try:
                ids = msgdir.list_out(msg_dir)
            except Exception:
                continue
            address = "%s/%s" % (self.run_id, name)
            for note_id in ids:
                try:
                    rec = msgdir.take_out(msg_dir, note_id)
                    if rec is None or rec.get("kind") != "question":
                        continue
                    text = rec.get("question")
                    entry = {"asker": address,
                             "text": text if isinstance(text, str) else "",
                             "admitted": False, "why": ""}
                    self.questions.append(entry)
                    status, reason = asks.admit_question(self.root, address,
                                                         msg_dir, rec,
                                                         asks.ask_main_max())
                    entry["admitted"] = status == "admitted"
                    if not entry["admitted"]:
                        entry["why"] = reason
                        if reason in ("run_limit", "no_listener"):
                            notes.queue_note(self.inbox(name), address,
                                             NOTICE % reason, sender="harness",
                                             kind="harness")
                except Exception:
                    continue

    def _relay_loop(self, stop_event) -> None:
        while not stop_event.wait(RELAY_POLL):
            try:
                self.poll_once()
            except Exception:
                pass

    def start(self) -> None:
        """Begin polling every RELAY_POLL seconds on a daemon thread; a second
        call is a no-op."""
        with self._lock:
            if self._thread is not None:
                return
            self._stop_event = threading.Event()
            self._thread = threading.Thread(target=self._relay_loop,
                                            args=(self._stop_event,),
                                            daemon=True, name="team-relay")
            self._thread.start()

    def stop(self) -> None:
        """Stop the thread, join it, and take one last pass: a question planted
        while the run ended is relayed (or refused), never left in a msg dir."""
        with self._lock:
            thread, stop = self._thread, self._stop_event
            self._thread = self._stop_event = None
        if thread is not None:
            stop.set()
            thread.join(timeout=5)
        self.poll_once()
        for name in list(self._envs):              # what the agents left running (Windows)
            leftovers.end(self.inbox(name))
