"""Phase 3 task 9: the pixel office's ground in the watch page -- nothing draws yet.

officeModel turns the runs the poll brings back into rooms of desks (poses, needs,
the walk-out of desks that left), officeLayout gives those rooms whole-pixel
geometry, and the keep-alive slot (slotHtml/keepAlive/fillSlots) carries one live
DOM node across the poll's HTML swap -- the canvas now, the composer later. The
node checks evaluate the page's whole script under the same stub tests/test_watch.py
prepares; the pure builders and the CSS are checked on its text."""
import json
import re
import shutil

import pytest

from test_watch import page_text, _page_fn, _page_true, _page_html


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_desk_pose_maps_tools():
    """The one pose map: a tool call of each class poses its robot (editing, reading,
    the terminal, the web -- a browser mcp browses, any other mcp just thinks), the
    model's own states think or sleep, and the unit's state outranks the mood entry:
    queued sleeps, done/cached are done, dropped/killed/"not run" leave grey."""
    assert _page_true(
        'var C=['
        'deskPose({state:"tool",cls:"edit",tool:"Edit",target:"a.py"},"running"),'
        'deskPose({state:"tool",cls:"read",tool:"Read",target:"b.py"},"running"),'
        'deskPose({state:"tool",cls:"shell",tool:"Bash",target:"make test"},"running"),'
        'deskPose({state:"tool",cls:"python",tool:"python3",target:"sweep.py"},"running"),'
        'deskPose({state:"tool",cls:"web",tool:"WebFetch",target:"x.com"},"running"),'
        'deskPose({state:"tool",cls:"mcp",tool:"mcp__browser__navigate"},"running"),'
        'deskPose({state:"tool",cls:"mcp",tool:"mcp__db__query"},"running"),'
        'deskPose({state:"thinking"},"running"),'
        'deskPose({state:"waiting",tool:"Task"},"running"),'
        'deskPose(null,"running"),'
        'deskPose(null,"queued"),'
        'deskPose(null,"done"),'
        'deskPose(null,"cached"),'
        'deskPose(null,"dropped"),'
        'deskPose(null,"not run")];'
        'JSON.stringify(C)===JSON.stringify(['
        '"typing","reading","terminal","terminal","browsing","browsing","thinking",'
        '"thinking","idle","thinking","idle","done","done","grey","grey"])')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_desk_address_forms():
    """A solo run's desk IS the run (its address is the bare id, the same key the msg
    flags arrive under); a swarm unit's desk is id/name."""
    assert _page_true(
        'deskAddress({id:"ab12cd34ef56",kind:"until-done"},"coder")==="ab12cd34ef56"&&'
        'deskAddress({id:"ab12cd34ef56",kind:"agent"},"agent")==="ab12cd34ef56"&&'
        'deskAddress({id:"ab12cd34ef56",kind:"swarm"},"alpha")==="ab12cd34ef56/alpha"')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_office_model_rooms_desks_cap_and_more():
    """Rooms, in the order given, from running runs only: a swarm of 20 working and 3
    queued units shows DESKS_SHOW=16 desks (working before queued) and says 7 more
    were left out; an ended run makes no room; a single-shot run is one desk named
    agent, and its room carries the raw kind, id and title the scene will hang on."""
    assert _page_true(
        'var units={},i;for(i=0;i<20;i++)units["r"+i]={state:"running",role:"coder"};'
        'for(i=0;i<3;i++)units["q"+i]={state:"queued",role:"coder"};'
        'var swarm={id:"ab12cd34ef56",kind:"swarm",state:"running",title:"s",units:units};'
        'var ended={id:"bbbbbbbbbbbb",kind:"agent",state:"ended",exit:0,title:"e"};'
        'var solo={id:"cccccccccccc",kind:"agent",state:"running",title:"solo"};'
        'var mem={last:{},gone:{},seen:{}};'
        'var R=officeModel([swarm,ended,solo],mem,100);'
        'R.length===2&&R[0].id==="ab12cd34ef56"&&R[0].kind==="swarm"&&'
        'R[0].title==="s"&&R[0].desks.length===16&&R[0].more===7&&'
        'R[0].desks[0].name==="r0"&&R[0].desks[0].key==="ab12cd34ef56/r0"&&'
        'R[0].desks[0].fam==="builder"&&R[0].desks[15].name==="r15"&&'
        'R[1].id==="cccccccccccc"&&R[1].kind==="agent"&&'
        'R[1].desks.length===1&&R[1].desks[0].name==="agent"&&'
        'R[1].desks[0].key==="cccccccccccc"&&R[1].desks[0].fam==="checker"')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_office_model_done_desk_leaves_after_10s():
    """The walk-out: a desk whose unit finished keeps its seat for GONE_KEEP seconds
    (pose done, no needs, its age ticking), then is deleted -- and a unit the run
    dropped leaves grey instead of done."""
    assert _page_true(
        'function runs(a,b){return [{id:"ab12cd34ef56",kind:"swarm",state:"running",'
        'title:"t",units:{a:a,b:b}}];}'
        'var run={state:"running",role:"coder"};'
        'var mem={last:{},gone:{},seen:{}};'
        'officeModel(runs(run,{state:"running",role:"worker"}),mem,100);'
        'var R=officeModel(runs({state:"done",role:"coder"},'
        '{state:"running",role:"worker"}),mem,101);'
        'var d=null;R[0].desks.forEach(function(x){if(x.name==="a")d=x;});'
        '!!d&&d.pose==="done"&&d.needs===""&&d.age===0&&R[0].desks.length===2&&'
        'mem.gone["ab12cd34ef56/a"].t===101&&'
        'officeModel(runs({state:"done",role:"coder"},'
        '{state:"running",role:"worker"}),mem,111)[0]'
        '.desks.filter(function(x){return x.name==="a";}).length===0&&'
        '!mem.gone["ab12cd34ef56/a"]')
    # a dropped unit's leaving desk is grey, and the run still lists it
    assert _page_true(
        'function runs(a,b){return [{id:"ab12cd34ef56",kind:"swarm",state:"running",'
        'title:"t",units:{a:a,b:b}}];}'
        'var mem={last:{},gone:{},seen:{}};'
        'officeModel(runs({state:"running",role:"coder"},'
        '{state:"running",role:"worker"}),mem,100);'
        'var R=officeModel(runs({state:"dropped",role:"coder"},'
        '{state:"running",role:"worker"}),mem,101);'
        'var d=null;R[0].desks.forEach(function(x){if(x.name==="a")d=x;});'
        '!!d&&d.pose==="grey"')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_office_model_needs_ask_and_attn():
    """needs: an open question makes the desk ask (and the label says it), a reply the
    tab has not read makes it ask too -- one already in mem.seen makes it nothing;
    a mood flag (swarm) or attention items (solo runs) make it attn, and the label
    says needs you."""
    assert _page_true(
        'var mem={last:{},gone:{},seen:{}};'
        'var r={id:"ab12cd34ef56",kind:"until-done",state:"running",title:"t",'
        'msg:{"ab12cd34ef56":{inbox:true,open_q:"q1",replies:[]}}};'
        'var d=officeModel([r],mem,100)[0].desks[0];'
        'd.needs==="ask"&&/, asked you a question$/.test(d.label)&&'
        'd.label.indexOf("coder")===0')
    # a replies id the tab has already seen is no ask; an unseen one is
    assert _page_true(
        'var r={id:"ab12cd34ef56",kind:"agent",state:"running",title:"t",'
        'msg:{"ab12cd34ef56":{inbox:true,open_q:null,replies:["x1"]}}};'
        'officeModel([r],{last:{},gone:{},seen:{x1:1}},100)[0].desks[0].needs===""&&'
        'officeModel([r],{last:{},gone:{},seen:{}},100)[0].desks[0].needs==="ask"')
    # a mood that needs you lights the desk attn, and its label says so
    assert _page_true(
        'var r={id:"ab12cd34ef56",kind:"swarm",state:"running",title:"t",'
        'units:{a:{state:"running",role:"reviewer"}},'
        'moods:{a:{state:"tool",cls:"shell",tool:"Bash",needs_you:true}}};'
        'var d=officeModel([r],{last:{},gone:{},seen:{}},100)[0].desks[0];'
        'd.needs==="attn"&&/, needs you$/.test(d.label)')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_office_layout_integer_scale():
    """The geometry stays on whole pixels: one integer SCALE for the whole scene from
    the width it was handed (2 at best, never below 2, and a missing or zero width
    simply scales 2), slots at whole x inside the room, and the scaled scene fits the
    width it asked for."""
    assert _page_true(
        'var rooms=[{id:"x",title:"t",kind:"swarm",more:0,'
        'desks:[{key:"k1"},{key:"k2"},{key:"k3"}]}];'
        'var L=officeLayout(rooms,1000);'
        'L.S>=2&&L.S<=4&&L.S===Math.floor(L.S)&&L.H===80&&'
        'L.rooms.length===1&&Object.keys(L.slots).length===3&&'
        'Object.keys(L.slots).every(function(k){var s=L.slots[k];'
        'return s.x===Math.floor(s.x)&&s.room===0;})&&'
        'L.slots.k1.x<L.slots.k2.x&&L.slots.k2.x<L.slots.k3.x&&'
        'L.rooms[0].moreX===null&&'
        '!(L.S>2&&L.W*L.S>1000)&&'
        'officeLayout(rooms,0).S===2&&officeLayout(rooms).S===2&&'
        'officeLayout([{id:"x",title:"t",kind:"swarm",more:2,'
        'desks:[{key:"k1"}]}],1000).rooms[0].moreX!==null')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_office_edge_shapes():
    """The pure ground on inputs it was not written for: no runs at all, a run whose
    units hold nulls, a msg flag whose replies is not a list, a mood entry that is a
    bare object, a killed run (no room of its own -- its desk leaves grey and keeps
    the room while it walks), a team unit addressed like a swarm one, and two
    identical polls that must leave the memory exactly as full as it was."""
    assert _page_true(
        'officeModel([],{last:{},gone:{},seen:{}},1) instanceof Array&&'
        'officeModel(null,{last:{},gone:{},seen:{}},1).length===0&&'
        'officeModel([{id:"ab12cd34ef56",kind:"swarm",state:"running",title:"t",'
        'units:{a:null,b:{state:"running",role:"coder"}}}],{last:{},gone:{},seen:{}},1)'
        '.length===1&&'
        'officeModel([{id:"ab12cd34ef56",kind:"agent",state:"running",title:"t",'
        'msg:{"ab12cd34ef56":{inbox:true,open_q:null,replies:"junk"}}}],'
        '{last:{},gone:{},seen:{}},1)[0].desks[0].needs===""&&'
        'loopPose({})==="thinking"&&'
        'loopPose({step:{name:"coding"},activity:{state:"tool",cls:"edit"}})==="typing"&&'
        'deskPose({},"running")==="thinking"&&'
        'deskPose({state:"tool"},"running")==="thinking"&&'
        'deskPose({state:"done"},"running")==="thinking"&&'
        'famKey("tester")==="tester"&&famKey(undefined)==="plain"&&'
        'famKey("nobody")==="plain"')
    # a killed run: no room of its own, and its desk walks out grey from a kept room
    assert _page_true(
        'var mem={last:{},gone:{},seen:{}};'
        'officeModel([{id:"ab12cd34ef56",kind:"agent",state:"running",title:"t"}],'
        'mem,100);'
        'var R=officeModel([{id:"ab12cd34ef56",kind:"agent",state:"killed",title:"t"}],'
        'mem,101);'
        'R.length===1&&R[0].desks.length===1&&R[0].desks[0].pose==="grey"&&'
        'R[0].id==="ab12cd34ef56"&&R[0].more===0&&'
        'officeModel([],mem,102)[0].desks[0].age===1&&'
        'officeModel([],mem,112).length===0')
    # the same poll twice: nothing leaves, nothing is added
    assert _page_true(
        'var mem={last:{},gone:{},seen:{}};'
        'var r=[{id:"ab12cd34ef56",kind:"team",state:"running",title:"t",'
        'units:{a:{state:"queued",role:"planner"}}}];'
        'officeModel(r,mem,100);var R=officeModel(r,mem,100);'
        'R.length===1&&R[0].desks.length===1&&'
        'R[0].desks[0].key==="ab12cd34ef56/a"&&R[0].desks[0].fam==="planner"&&'
        'Object.keys(mem.gone).length===0&&'
        'Object.keys(mem.last).length===1')
    # a desk that left comes back: one desk, live pose, nothing parked in gone
    assert _page_true(
        'function runs(a,b){return [{id:"ab12cd34ef56",kind:"swarm",state:"running",'
        'title:"t",units:{a:a,b:b}}];}'
        'var mem={last:{},gone:{},seen:{}};'
        'officeModel(runs({state:"running",role:"coder"},'
        '{state:"running",role:"worker"}),mem,100);'
        'officeModel(runs({state:"done",role:"coder"},'
        '{state:"running",role:"worker"}),mem,101);'
        'var R=officeModel(runs({state:"running",role:"coder",'
        'activity:{state:"tool",cls:"edit",tool:"Edit"}},'
        '{state:"running",role:"worker"}),mem,102);'
        'R[0].desks.length===2&&'
        'R[0].desks.filter(function(x){return x.name==="a";}).length===1&&'
        'R[0].desks.filter(function(x){return x.name==="a";})[0].pose==="typing"&&'
        'R[0].desks.filter(function(x){return x.name==="a";})[0].age===null&&'
        'Object.keys(mem.gone).length===0')
    # askNames: a kind the office never desks for stays quiet, a unit that is not a
    # desk (done) stays quiet, a unicode unit name still names its open question
    assert _page_true(
        'askNames([{id:"ab12cd34ef56",kind:"weird",state:"running",'
        'msg:{"ab12cd34ef56":{open_q:"q"}}}]).length===0&&'
        'askNames([{id:"ab12cd34ef56",kind:"swarm",state:"running",'
        'units:{a:{state:"done",role:"coder"}},'
        'msg:{"ab12cd34ef56/a":{open_q:"q"}}}]).length===0&&'
        'askNames([{id:"ab12cd34ef56",kind:"swarm",state:"running",'
        'units:{"ü":{state:"queued",role:"coder"}},'
        'msg:{"ab12cd34ef56/ü":{open_q:"q"}}}]).join()==="ü"&&'
        'askNames([{id:"ab12cd34ef56",kind:"until-done",state:"ended",exit:0,'
        'msg:{"ab12cd34ef56":{open_q:"q"}}}]).length===0')
    # a huge phase: the cap holds and the +N room still lays out on whole pixels
    assert _page_true(
        'var us={},i;for(i=0;i<500;i++)us["u"+i]={state:"running",role:"coder"};'
        'var mem={last:{},gone:{},seen:{}};'
        'var R=officeModel([{id:"aaaaaaaaaaaa",kind:"swarm",state:"running",'
        'title:"t",units:us}],mem,1);'
        'R.length===1&&R[0].desks.length===16&&R[0].more===484&&'
        'Object.keys(mem.last).length===16;'
        'var L=officeLayout(R,1000);'
        'L.S===Math.floor(L.S)&&L.S>=2&&L.S<=4&&'
        'Object.keys(L.slots).length===16&&'
        'Object.keys(L.slots).every(function(k){return L.slots[k].x===Math.floor(L.slots[k].x);})&&'
        'L.rooms[0].moreX!==null&&L.rooms[0].moreX===Math.floor(L.rooms[0].moreX)&&'
        '!(L.S>2&&L.W*L.S>1000)')
    # a hostile unit name reaches the shout only escaped
    h = _page_html(
        'overview([{id:"ab12cd34ef56",kind:"swarm",state:"running",title:"t",'
        'units:{"<b onclick=\\"data-ok=1\\">":{state:"running",role:"coder"}},'
        'msg:{"ab12cd34ef56/<b onclick=\\"data-ok=1\\">":{inbox:true,open_q:"q",'
        'replies:[]}}}' '])')
    assert "<b onclick" not in h
    assert "&lt;b onclick=&quot;data-ok=1&quot;&gt; asked you a question." in h


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_slots_are_constant_html_and_refilled_after_swap():
    """The slot's HTML is fixed (an unchanged section keeps its live node), swap()
    refills the slots as its last act, and a node parked under a name is grafted
    into the slot -- and only into a slot that does not already hold it."""
    assert _page_true(
        'slotHtml("office")==='+
        "'<div class=\"slot\" data-slot=\"office\"></div>'")
    assert "fillSlots()" in _page_fn("swap")
    assert _page_true(
        'var el={getAttribute:function(){return "office"},'
        'appendChild:function(n){this.got=n}};'
        'app={querySelectorAll:function(){return [el]}};'
        'keepAlive("office",{x:1});fillSlots();el.got&&el.got.x===1')


def test_office_tokens_in_the_three_root_blocks():
    """Every office colour is set in all three theme blocks (light, the dark media
    query and the forced dark) and nowhere else: three definitions each, and the
    page's own ink tokens are still at their three."""
    text = page_text()
    for tok in ("--wall:", "--pipe:", "--plate-ink:", "--you-soft:"):
        assert text.count(tok) == 3, tok
    assert text.count("--run-ink:") == 3


def test_new_css_is_prefixed():
    """The office CSS joins the page's one style block under the o- prefix, never on
    a name the page already uses or would reuse: no unprefixed .office/.scene/
    .plate/.hit/.say (and no .card/.chip/.btn from the mockup), the canvas rule and
    the display:contents slot rule are there, and the reduced-motion block still
    promises the bubbles no transition."""
    text = page_text()
    css = text[text.index("<style>") + len("<style>"):text.index("</style>")]
    for bad in (".office{", ".scene{", ".plate{", ".hit{", ".say{",
                ".card{", ".chip{", ".btn{"):
        assert bad not in css, bad
    assert ".o-scene canvas{" in css
    assert ".slot{display:contents}" in css
    assert "@media (prefers-reduced-motion:reduce){" in css
    assert ".o-say{transition:none}" in css


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_overview_floor_has_office_slot_and_needs():
    """The floor: the same two lines of words, the office's seat while runs are live
    (the empty state stays exactly as it was, slotless), and the one shout -- every
    name with an open question, asked you a question (questions for two or more)."""
    h = _page_html('overview([{id:"ab12cd34ef56",kind:"until-done",state:"running",'
                   'title:"t",elapsed:5,start:1,'
                   'msg:{"ab12cd34ef56":{inbox:true,open_q:"q1",replies:[]}}}])')
    assert "<h1>1 agent at work</h1>" in h
    assert "coder asked you a question." in h
    assert 'class="o-needs"' in h
    assert 'data-slot="office"' in h
    assert '<section class="floor o-office">' in h
    e = _page_html('overview([])')
    assert "data-slot" not in e


# ---------------------------------------------------------------- task 10: the scene

@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_script_loads_under_node_stub_with_office():
    """The drawing joins the load: the whole page script still runs under the DOM
    stub (so nothing touches a canvas at load), the drawing functions are there,
    and mounting without a DOM builds nothing -- officeMount simply says no."""
    assert _page_true('typeof drawRobot==="function"&&typeof officeMount==="function"&&'
                      'officeMount()===null')


def test_desk_hits_are_labelled_buttons():
    """Every desk carries a real focusable button over its slot: labelled with the
    desk's own words, pressed when selected, keyed by data-sel (and a data-fk of
    desk:<address> so the poll's swap hands the focus straight back); the words go
    in as text nodes only -- never through HTML."""
    hit = _page_fn("placeOverlay")
    for need in ("o-hit", "aria-label", "desk:", "data-sel", "textContent"):
        assert need in hit, need
    assert "innerHTML" not in hit


def test_the_desk_click_is_one_delegated_listener():
    """The desks are covered by exactly one document click listener (polling the
    scene with per-button handlers would re-bind them every re-layout): it fires
    only when the click bubbled up from a button.o-hit, and then picks that desk
    from the scene, so its card scrolls into view."""
    src = _page_fn("selectAgent")          # the listener rides along just below
    assert 'closest("button.o-hit")' in src
    assert 'selectAgent(b.getAttribute("data-sel"),true)' in src
    assert page_text().count('closest("button.o-hit")') == 1


def test_office_freezes_on_still_and_reduced_motion():
    """The heartbeat obeys every stillness: the tab's own pause and the OS's
    reduced-motion both freeze the frame counter, and a hidden tab draws nothing
    at all -- no pixels, no battery."""
    tick = _page_fn("officeTick")
    for need in ("getStill()", "reducedMotion()", "document.hidden"):
        assert need in tick, need
    assert "prefers-reduced-motion" in _page_fn("reducedMotion")


def test_no_unguarded_canvas_at_load():
    """The one canvas the page ever asks for a context is the scene's, inside
    officeMount, and the answer is null-checked before anything is drawn with it
    -- a headless or old browser simply gets no room, never an exception. The page
    asks nowhere else."""
    text = page_text()
    at = text.index("function officeMount(")
    src = text[at:text.index("\nfunction ", at + 1)]
    assert "getContext" in src and ("!ctx" in src or "ctx==null" in src)
    assert text.count("getContext(") == 1


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_select_agent_scrolls_and_keeps_choice():
    """Picking an agent from the scene paints its card and scrolls the matching
    card into view (gently, unless the page is still); the choice is the tab's,
    kept in sessionStorage (wrapped, like every storage access) and read back on
    load -- and under the stub a pick still lands in sel."""
    pick = _page_fn("selectAgent")
    for need in ("qwen-watch-sel", "scrollIntoView", "try{"):
        assert need in pick, need
    assert _page_true('selectAgent("ab12cd34ef56/alpha",false),sel==="ab12cd34ef56/alpha"')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_the_scene_mounts_draws_and_survives_the_poll():
    """Hand the page a fake DOM (a canvas that counts its strokes, mini nodes) and
    the office really lives: officeMount builds the one kept node, the heartbeat
    paints pixels, the overlay carries the words (the mailbox label, the room
    title, a plate per desk and the +N one, one labelled button per desk), a pick
    lights its button and scrolls the card, and a poll that changed nothing
    recreates nothing -- while a poll with new desks re-lays out and cleans the
    old overlay out with it."""
    assert _page_true('''
      (function(){
      var ops=0,made=0,scroll=null;
      global.addEventListener=function(){};
      global.devicePixelRatio=2;
      global.getComputedStyle=function(){
        return {getPropertyValue:function(){return " #A1B2C3 "}};};
      function mnode(tag){var n={tag:tag,children:[],attrs:{},style:{},parentNode:null,
        setAttribute:function(k,v){this.attrs[k]=String(v);},
        getAttribute:function(k){return this.attrs[k]===undefined?null:this.attrs[k];},
        appendChild:function(c){this.children.push(c);c.parentNode=n;return c;},
        removeChild:function(c){var i=this.children.indexOf(c);
          if(i>=0)this.children.splice(i,1);c.parentNode=null;return c;},
        contains:function(){return false;},
        querySelectorAll:function(s){var cls=s.split(","),out=[];
          (function walk(m){m.children.forEach(function(k){
            for(var i=0;i<cls.length;i++)
              if(k.className===cls[i].trim().slice(1)){out.push(k);break;}
            walk(k);});})(n);return out;}};
        return n;}
      document.createElement=function(tag){made++;var n=mnode(tag);
        if(tag==="canvas")n.getContext=function(){return {fillStyle:"",globalAlpha:1,
          imageSmoothingEnabled:true,fillRect:function(){ops++;},
          clearRect:function(){ops++;},save:function(){},restore:function(){},
          setTransform:function(){ops++;}};};
        return n;};
      var mqH=null,winH=null;
      global.matchMedia=function(){return {matches:false,
        addEventListener:function(t,f){if(t==="change")mqH=f;}};};
      global.addEventListener=function(t,f){winH=f;};
      global.clearTimeout=function(){};
      global.setTimeout=function(f){f();return 0;};
      var poses=["typing","reading","terminal","browsing","thinking","idle","done","grey"];
      var desks=[],i;
      for(i=0;i<poses.length;i++)desks.push({key:"ab12cd34ef56/u"+i,
        address:"ab12cd34ef56/u"+i,name:i===2?"ünït":"u"+i,fam:"builder",pose:poses[i],
        needs:i===0?"ask":(i===1?"attn":""),label:"u"+i+", working",
        age:i===7?9.6:null});
      var rooms=[{id:"ab12cd34ef56",title:"t",kind:"swarm",more:2,desks:desks}];
      document.querySelectorAll=function(){return [{
        getAttribute:function(){return "ab12cd34ef56/u3";},
        scrollIntoView:function(o){scroll=o;}}];};
      officeUpdate(rooms);
      var sc=officeMount();
      officeTick();
      var madeM=made,o1=ops;mqH();officeTick();       // scheme flips: redraw, not rebuild
      var repainted=ops>o1&&!dirty&&made===madeM;
      var madeR=made;winH();
      var reLayouted=made>madeR;                      // resize re-lays the scene out
      var kids=sc.children;
      var buttons=kids.filter(function(k){return k.tag==="button";});
      var plates=kids.filter(function(k){return k.className==="o-plate";});
      var ok=sc.className==="o-scene"&&KEPT["office"]===sc&&ops>0&&
        repainted&&reLayouted&&
        kids.filter(function(k){return k.tag==="canvas";})[0].attrs["aria-hidden"]==="true"&&
        buttons.length===8&&plates.length===9&&
        kids.filter(function(k){return k.className==="o-room-title";})[0].title===
          "t, Swarm"&&
        kids.filter(function(k){return k.className==="o-mail-label";})[0]
          .textContent==="you, main"&&
        plates[2].textContent==="ünït"&&
        plates[8].textContent==="+2 more"&&
        buttons[0].getAttribute("data-sel")==="ab12cd34ef56/u0"&&
        buttons[0].getAttribute("data-fk")==="desk:ab12cd34ef56/u0"&&
        buttons[0].getAttribute("aria-label")==="u0, working"&&
        buttons[0].getAttribute("aria-pressed")==="false"&&buttons[0].type==="button";
      var madeAfter=made;
      document.hidden=true;officeUpdate(rooms);var h0=frame;officeTick();
      var tabHeld=frame===h0;                     // a hidden tab draws nothing
      document.hidden=false;
      global.localStorage.setItem("qwen-watch-still","1");
      var s0=frame;officeTick();
      var froze=frame===s0;                        // still mode: the counter stops
      var o2=ops;officeTick();officeTick();
      var idleClean=ops===o2;                      // and a clean frame draws no pixels
      global.localStorage.setItem("qwen-watch-still","0");
      officeUpdate(rooms);                         // the same poll: nothing is rebuilt
      selectAgent("ab12cd34ef56/u3",true);
      officeUpdate(rooms);                         // the labels follow the choice
      ok=ok&&tabHeld&&froze&&idleClean&&made===madeAfter&&
        buttons[3].getAttribute("aria-pressed")==="true"&&
        buttons[0].getAttribute("aria-pressed")==="false"&&
        scroll&&scroll.block==="center"&&scroll.behavior==="smooth";
      officeUpdate([{id:"ab12cd34ef56",title:"t",kind:"swarm",more:0,
        desks:desks.slice(0,7)}]);                 // desks gone: re-laid out, cleaned
      ok=ok&&made>madeAfter&&
        sc.querySelectorAll(".o-hit").length===7&&
        sc.querySelectorAll(".o-plate").length===7&&sc.children.length===17;
      officeUpdate(null);officeTick();             // no rooms at all: the strip alone
      return ok&&sc.children.length===2&&sc.querySelectorAll(".o-hit").length===0;})();''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_office_refuses_a_canvas_that_cannot_paint():
    """A browser whose canvas cannot answer for a 2d context -- no getContext at
    all, or one that hands back null -- simply gets no room: officeMount says null
    each time, keeps nothing, and the page goes on without it."""
    assert _page_true('(function(){'
      'document.createElement=function(){return {};};'
      'var noCtx=officeMount()===null&&!KEPT["office"];'
      'document.createElement=function(){return {getContext:function(){return null}};};'
      'return noCtx&&officeMount()===null&&!KEPT["office"];})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_a_choice_survives_a_browser_that_refuses_storage():
    """Private mode does not veto the pick: the store throws, the wrapped write
    swallows it, and the choice still lands -- like every other storage access
    on this page, the office's keeps working without the storage."""
    assert _page_true('(function(){sessionStorage.setItem=function(){throw new Error("no")};'
      'selectAgent("ab12cd34ef56/alpha",false);return sel==="ab12cd34ef56/alpha";})()')


# ------------------------------------------- task 11: the send key and the thread

K32 = "0123456789abcdef0123456789abcdef"   # a 32-hex send key, as `watch.py url --send` prints

# one thread's items: a page note that is cut no more (its text is hostile), a
# waiting main ask, the agent's reply, a finding shared to two units, an open
# question with options and an answered one
BASE_ITEMS = [
    '{"key":"note:n1","kind":"note","id":"n1","t":1700000000,"who":"you",'
    '"text":"<script>x</script>","cut":false,"state":"delivered",'
    '"state_t":1700000010,"reason":null,"answers":null}',
    '{"key":"ask:a1","kind":"ask","id":"a1","t":1700000020,"who":"main",'
    '"text":"How far along are you?","cut":false,"state":"delivered",'
    '"state_t":1700000021,"reason":null,"answers":null,"reply":"waiting"}',
    '{"key":"reply:a1","kind":"reply","id":"a1","reply_to":"a1","t":1700000090,'
    '"who":"coder","text":"Round 3: 11 of 14 checks pass.","cut":false}',
    '{"key":"share_out:f1","kind":"share_out","id":"f1","t":1700000030,'
    '"who":"coder","text":"off-by-one at queue.py:88","cut":false,'
    '"to":["alpha","beta"]}',
    '{"key":"question:q1","kind":"question","id":"q1","q":"q1","t":1700000040,'
    '"who":"coder","text":"Empty string or None?","cut":false,"options":["A","B"],'
    '"qstate":"open","by":null,"at":null,"reason":null}',
    '{"key":"question:q2","kind":"question","id":"q2","q":"q2","t":1700000050,'
    '"who":"coder","text":"Use the csv module?","cut":false,"options":[],'
    '"qstate":"answered","by":"main","at":1700000060,"reason":null}']

CUT_ITEM = ('{"key":"note:n2","kind":"note","id":"n2","t":1700000070,"who":"you",'
            '"text":"a note the viewer cut short","cut":true,"state":"queued",'
            '"state_t":null,"reason":null,"answers":null}')


def _thread_expr(*extra_items):
    """The snippet that answers with the whole thread of "ab12cd34ef56", the base
    items plus any extra ones, under the key."""
    items = BASE_ITEMS + list(extra_items)
    return ('KEY_OK=true;threads["ab12cd34ef56"]='
            '{"address":"ab12cd34ef56","name":"coder","running":true,"inbox":true,'
            '"can_send":true,"why":null,"total":%d,"items":[%s]};'
            'threadHtml("ab12cd34ef56","coder")' % (len(items), ",".join(items)))


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_parse_hash_grammar():
    """The address bar hands the page its two facts: a part key=K whose K is 32
    hex digits is the send key, the first part that is not a key part is the run
    id ("" when there is none) -- and a part that only LOOKS like a key (XYZ) is
    no key at all and says nothing."""
    out = _page_html(
        'JSON.stringify(['
        'parseHash("#key=' + K32 + '"),'
        'parseHash("#ab12cd34ef56&key=' + K32 + '"),'
        'parseHash("#ab12cd34ef56"),'
        'parseHash(""),'
        'parseHash("#key=XYZ")])')
    assert json.loads(out) == [
        {"id": "", "key": K32},
        {"id": "ab12cd34ef56", "key": K32},
        {"id": "ab12cd34ef56", "key": None},
        {"id": "", "key": None},
        {"id": "", "key": None}]


def test_render_reads_run_id_without_key():
    """The poll asks for the RUN, not the whole hash: with a send link open the
    run id is one part of the hash, so render() reads it through parseHash --
    the old slice(1) would fetch a run called "<id>&key=<K>"."""
    r = _page_fn("render")
    assert "parseHash(location.hash).id" in r
    assert "location.hash.slice(1)" not in r


def test_key_taken_before_first_render():
    """A send link is taken from the address bar once, before the first paint:
    the key moves into localStorage (wrapped), the URL is rewritten without it
    (only when the browser can replaceState, checked through typeof history),
    and none of this happens after the first render. Either way the load then
    ASKS /api/auth -- that is the keyless localhost page's own check."""
    text = page_text()
    assert text.index("takeKeyFromHash();") < text.index("render(); setInterval(render,2500);")
    fn = _page_fn("takeKeyFromHash")
    for need in ("replaceState", "KEY_STORE", "typeof history", "localStorage"):
        assert need in fn, need
    assert fn.count("checkKey()") == 2               # both branches: held or keyless


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_thread_html_copy_and_escaping():
    """The thread is the mockup's chat: the page note says "You, ..." with its
    delivery stamp, the main ask "Main session, ..., asked" with its typing dots
    and live wait, the reply "coder, ..., reply", the shared finding "shared with"
    its two units, the open question asks with its option buttons (and Write my
    own answer), the answered one says by whom; every message word is esc()'d --
    the note's <script> reaches the HTML only as text."""
    h = _page_html(_thread_expr())
    for need in ("&lt;script&gt;", "You, ", "✓ delivered ", "Main session, ", ", asked",
                 "waiting for a reply, ", "coder, ", ", reply", "shared with", "asks you",
                 'data-opt="A"', "Write my own answer", "Answered by main at ",
                 'data-slot="composer"'):
        assert need in h, need
    assert "<script>x" not in h
    # the composer branch closes exactly its own boxes: an extra </div> here would
    # silently close the run card (or the detail's thread section) over in the DOM
    assert h.count("<div") == h.count("</div>")
    assert h.count("<span") == h.count("</span>")


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_row_messages_button_outside_link():
    """A desk with an inbox gets a Messages button on its row -- inside .a2,
    beside the facts and NEVER inside the name's <a> (a control in a link is
    invalid HTML and untouchable); an open question hangs the asks-you chip."""
    h = _page_html('overview([{id:"ab12cd34ef56",kind:"swarm",state:"running",'
                   '"title":"t","units":{"alpha":{"state":"running","role":"coder"}},'
                   '"msg":{"ab12cd34ef56/alpha":{"inbox":true,"open_q":"q2","replies":[]}}}'
                   '])')
    assert 'class="m-open" data-sel="ab12cd34ef56/alpha"' in h
    assert "asks you" in h
    i = h.index('class="m-open"')
    before = h[:i]
    last_open = before.rfind("<a ")          # the innermost anchor still open at the button
    assert last_open < 0 or "</a>" in before[last_open:]


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_read_only_and_why_copy():
    """No proven key, no send: the thread's place under the head is the passcode
    form -- the ask naming qwen-agent --watch-passcode, the input and the Unlock
    button -- and no composer slot (the refusal line joins only after a try was
    refused). With a key but no send left, the thread says why: finished, or
    messaging off -- and neither box holds the composer's slot. Before the first
    answer: Loading."""
    for h in (
        _page_html('threadHtml("ab12cd34ef56","coder")'),      # KEY_OK starts false
        _page_html('KEY_OK=true;threadHtml("ab12cd34ef56","coder")'),   # nothing back yet
        _page_html('KEY_OK=true;threads["ab12cd34ef56"]={"name":"coder","can_send":false,'
                   '"why":"finished","items":[],"total":0};threadHtml("ab12cd34ef56","coder")'),
        _page_html('KEY_OK=true;threads["ab12cd34ef56"]={"name":"coder","can_send":false,'
                   '"why":"messaging off","items":[],"total":0};threadHtml("ab12cd34ef56","coder")')):
        # every box the thread opens, it closes itself: an unbalanced tail would
        # close the enclosing run card or thread section over in the DOM
        assert h.count("<div") == h.count("</div>")
    h = _page_html('threadHtml("ab12cd34ef56","coder")')
    for need in ("Sending needs the passcode",
                 "Ask the Claude session that started the run for it",
                 "qwen-agent --watch-passcode",
                 '<input type="text" name="pass"', 'placeholder="passcode"',
                 'autocomplete="off"', 'spellcheck="false"',
                 '<button type="submit"', "Unlock</button>"):
        assert need in h, need
    assert "That passcode did not work" not in h     # only after a try was refused
    assert 'data-slot="composer"' not in h
    h = _page_html('KEY_OK=true;threadHtml("ab12cd34ef56","coder")')
    assert "Loading messages…" in h                      # nothing back yet
    assert 'data-slot="composer"' not in h
    h = _page_html('KEY_OK=true;threads["ab12cd34ef56"]={"name":"coder","can_send":false,'
                   '"why":"finished","items":[],"total":0};threadHtml("ab12cd34ef56","coder")')
    assert "coder has finished, so it can't receive messages. Its thread stays here to read." in h
    assert 'data-slot="composer"' not in h
    h = _page_html('KEY_OK=true;threads["ab12cd34ef56"]={"name":"coder","can_send":false,'
                   '"why":"messaging off","items":[],"total":0};threadHtml("ab12cd34ef56","coder")')
    assert "coder has messaging off, so it has no thread or send box." in h
    assert 'data-slot="composer"' not in h


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_thread_buttons_carry_focus_keys():
    """Every button a poll can re-render -- the question's options, Write my own
    answer, Show full -- carries a data-fk, so refocus finds the focused one
    again after the swap: not one <button without one."""
    h = _page_html(_thread_expr(CUT_ITEM))
    assert "Show full" in h
    assert h.count("<button") == h.count('data-fk="')


def test_mss_tick_and_no_reply_label():
    """The ask's wait ticks as M:SS (the mss format the ticker fills), and once
    the reply has owed ten minutes the whole line stops counting and reads its
    own verdict: no reply yet, still listening."""
    t = _page_fn("tickAll")
    assert '"mss"' in t
    assert "no reply yet, still listening" in t


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_the_key_lives_in_the_tab_and_dies_when_the_viewer_refuses_it():
    """A send link hands the tab its key: KEY and localStorage agree (an old
    tab's sessionStorage still answers for it), and the hash's key part is no
    longer the page's business; dropKey -- what a 403 triggers -- forgets it in
    BOTH stores at once."""
    assert _page_true('(function(){location.hash="#key="+"0".repeat(32);takeKeyFromHash();'
      'var kept=KEY==="0".repeat(32)&&'
      'localStorage.getItem("qwen-watch-key")===KEY;'
      'sessionStorage.setItem("qwen-watch-key",KEY);'
      'dropKey();'
      'return kept&&KEY===null&&KEY_OK===false&&'
      'localStorage.getItem("qwen-watch-key")===null&&'
      'sessionStorage.getItem("qwen-watch-key")===null;})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_passcode_form_unlocks_and_remembers():
    """The page the viewer answers 403 read-only is not a dead page: the thread
    shows the passcode FORM -- the ask naming the Claude session, the input, the
    Unlock button. Submitting folds what was typed (trim, lower case), sets KEY,
    keeps it in localStorage under qwen-watch-key and re-asks /api/auth with it.
    A 200 then opens the composer; a read-only 403 to the typed value drops it,
    keeps the form and says "That passcode did not work." -- and the re-rendered
    input holds no value."""
    h = _page_html('threadHtml("ab12cd34ef56","coder")')      # the 403 page's thread
    assert 'name="pass"' in h and "Unlock" in h               # (KEY_OK never got a 200)
    # a fetch shaped like a RESOLVED promise all the way through postJson: the
    # body reaches the check's handler as {status,data} (the mf() stub answers
    # postJson's own reading only; the check chain needs the value threaded)
    af = ('function af(st,body){global.fetch=function(p,o){af.calls.push([p,o]);'
          'return {then:function(onF){var res={status:st,json:function(){return {'
          'then:function(ok){return ok(body);}};}};var v=onF(res);'
          'return {then:function(onG){return onG(v);}};}};};af.calls=[];}')
    assert _page_true('(function(){' + af +
        'KEY=null;KEY_OK=false;passAsked=false;passBad=false;keyChecking=false;'
        # a typed passcode: folded, kept, asked for -- and refused
        'af(403,{ok:false,error:"read-only"});'
        'unlockPasscode(" K7M2-9QXP-4TFH ");'
        'if(!(af.calls.length===1&&af.calls[0][0]==="/api/auth"&&'
        'af.calls[0][1].headers["X-Qwen-Watch-Key"]==="k7m2-9qxp-4tfh"))return false;'
        'if(!(KEY===null&&passBad===true&&keyChecking===false))return false;'
        'if(localStorage.getItem("qwen-watch-key")!==null)return false;'  # dropKey's too
        'var h1=threadHtml("ab12cd34ef56","coder");'
        'if(!(h1.indexOf("That passcode did not work.")>=0&&'
        'h1.indexOf("name=\\"pass\\"")>=0&&h1.indexOf("value=")<0))return false;'
        # the right one this time: folded, kept, asked, 200 -- the composer is there now
        'af(200,{ok:true,local:false});'
        'unlockPasscode("k7m2-9qxp-4tfh");'
        'if(!(KEY_OK===true&&AUTH_LOCAL===false&&passBad===false&&'
        'localStorage.getItem("qwen-watch-key")==="k7m2-9qxp-4tfh"))return false;'
        'threads["ab12cd34ef56"]={name:"coder",can_send:true,why:null,'
        'items:[],total:0};'
        'var h2=threadHtml("ab12cd34ef56","coder");'
        'return h2.indexOf("data-slot=\\"composer\\"")>=0&&'
        'h2.indexOf("That passcode did not work")<0&&'
        'h2.indexOf("name=\\"pass\\"")<0;})()')
    # a store poisoned with something that is no key shape -- a typed non-Latin1
    # string a browser would refuse to even put in a header -- is dropped on read
    # (and with it the storage), never carried into a fetch that would throw the
    # load script down; the keyless check still runs
    assert _page_true('(function(){localStorage.setItem("qwen-watch-key","oöps");'
      'sessionStorage.setItem("qwen-watch-key","k7m2-9qxp-4tfh");'
      'KEY=null;KEY_OK=false;keyChecking=false;var asked=0;'
      'global.fetch=function(){asked++;'
      'return {then:function(){return this},catch:function(){return this}};};'
      'location.hash="";takeKeyFromHash();'
      'return KEY===null&&localStorage.getItem("qwen-watch-key")===null&&'
      'sessionStorage.getItem("qwen-watch-key")===null&&asked===1;})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_fetch_thread_needs_the_key_and_one_fetch_per_address():
    """Without a key the thread is never asked for (no 403s to answer); with one,
    the in-flight flag keeps one fetch per address across overlapping polls."""
    assert _page_true('(function(){fetchThread("ab12cd34ef56");'
      'return !threads["ab12cd34ef56"]&&!threadBusy["ab12cd34ef56"];})()')
    assert _page_true('(function(){KEY_OK=true;fetchThread("ab12cd34ef56");'
      'return threadBusy["ab12cd34ef56"]===1&&!threads["ab12cd34ef56"];})()')


def test_post_json_carries_the_key_header():
    """The one POST path puts the key in the X-Qwen-Watch-Key header (a constant
    of the same name the server answers to), posts JSON, caches nothing, and
    drops a dead key when the viewer says 403."""
    text = page_text()
    assert 'var KEY_HEADER="X-Qwen-Watch-Key",KEY_STORE="qwen-watch-key",' \
           'KEY=null,KEY_OK=false,' in text
    assert "AUTH_LOCAL=false;" in text           # the /api/auth body's `local`
    pj = _page_fn("postJson")
    assert 'method:"POST"' in pj and '"no-store"' in pj and "KEY_HEADER" in pj
    assert "403" in pj and "dropKey()" in pj


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_opening_a_thread_reads_its_replies():
    """The desk lit "asked you" because a reply this tab had not read was
    waiting; opening the thread marks the selected address's reply ids seen, so
    the office memory holds them and the desk calms down."""
    assert _page_true('(function(){lastData={runs:[{id:"ab12cd34ef56",kind:"swarm",'
      '"state":"running","title":"t","msg":{"ab12cd34ef56/alpha":{"inbox":true,'
      '"open_q":null,"replies":["r1","r2"]}}}]},'
      'markThreadSeen("ab12cd34ef56/alpha");'
      'return OFFICE_MEM.seen.r1===1&&OFFICE_MEM.seen.r2===1;})()')


# ------------------------------------------------------- edges the spec left implied

@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_parse_hash_edge_forms():
    """The key grammar is exact: 32 hex digits or the passcode's three groups of
    four -- both lower-cased FIRST, so a passcode read off a screen in upper case
    is the key it shows (31 hex is not, an empty value is not, a passcode-shaped
    string holding 0/1/i/l/o is not) -- the hash may come with or without its
    leading #, a part that merely starts with the word key is the run id, and
    when two key parts appear the first real one wins."""
    out = _page_html(
        'JSON.stringify(['
        'parseHash("#key=" + "ABCDEF0123456789".repeat(2)),'         # UPPER hex: folds in
        'parseHash("#key=ABCDEF0123456789ABCDEF0123456789ABCD"),'   # 36 chars: no shape
        'parseHash("#key=' + K32[:-1] + '"),'                        # 31 hex: ignored
        'parseHash("#key="),'                                        # empty: ignored
        'parseHash("key=' + K32 + '"),'                               # no leading #: fine
        'parseHash("#keyme"),'                                       # starts like key: the id
        'parseHash("#key=zz&key=' + K32 + '"),'                      # junk then the real key
        'parseHash("#' + K32 + '&key=zz"),'                          # an id that IS 32 hex
        'parseHash("#&key=' + K32 + '"),'                            # bare &: empty id, real key
        'parseHash("#key=K7M2-9QXP-4TFH"),'                          # a passcode, upper: folds
        'parseHash("#key=k7m2-9qxp-4tfh"),'                          # the same, typed right
        'parseHash("#key=oooo-oooo-oooo"),'                          # the alphabet drops o
        'parseHash("#key=k7m2-9qxp"),'                                # two groups: not the shape
        'parseHash(null)])')
    assert json.loads(out) == [
        {"id": "", "key": "abcdef0123456789abcdef0123456789"},       # folded lower
        {"id": "", "key": None},                                      # 36, 31, empty:
        {"id": "", "key": None},                                      # all no shape,
        {"id": "", "key": None},                                      # all ignored
        {"id": "", "key": K32},
        {"id": "keyme", "key": None},
        {"id": "", "key": K32},
        {"id": K32, "key": None},
        {"id": "", "key": K32},
        {"id": "", "key": "k7m2-9qxp-4tfh"},
        {"id": "", "key": "k7m2-9qxp-4tfh"},
        {"id": "", "key": None},
        {"id": "", "key": None},
        {"id": "", "key": None}]


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_take_key_survives_a_browser_that_refuses_storage():
    """A private window takes the link as well as a normal one: both wrapped
    stores throw on write and on read, the key still becomes the tab's for this
    load, and a later load with a clean hash walks localStorage to sessionStorage
    to nothing -- wrapped every step, without an exception."""
    assert _page_true('(function(){localStorage.setItem=function(){throw new Error("no")};'
      'localStorage.getItem=function(){throw new Error("no")};'
      'sessionStorage.setItem=function(){throw new Error("no")};'
      'sessionStorage.getItem=function(){throw new Error("no")};'
      'location.hash="#key=' + K32 + '";takeKeyFromHash();'
      'if(KEY!==' + '"' + K32 + '")return false;'
      'location.hash="";takeKeyFromHash();return KEY===null;})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_msg_html_on_junk_items_escapes_and_never_throws():
    """Messages are DATA: an item of an unknown kind, a null text, an undelivered
    share whose reason carries markup, options that are not a list and a question
    id that carries quotes all come back as safe HTML -- and every button the junk
    produced still carries its focus key."""
    h = _page_html('KEY_OK=true;threads["j"]={"can_send":false,"why":null,"items":['
                   '{"key":"weird:w1","kind":"whatever","t":1700000000,"text":null,'
                   '"who":"you"},'
                   '{"key":"share_in:s1","kind":"share_in","id":"s1","t":1700000000,'
                   '"who":"<img src=x>","text":"ok","cut":false,"state":"undelivered",'
                   '"state_t":null,"reason":"<b>gone</b>"},'
                   '{"key":"question:q1","kind":"question","id":"q1","q":"q\\"1",'
                   '"t":1700000000,"who":"coder","text":"which?","cut":false,'
                   '"options":"not a list","qstate":"open","by":null,"at":null,'
                   '"reason":null}'
                   ']};msgHtml(threads["j"].items[2],"coder")')
    assert "q&quot;1" in h and 'q"1' not in h          # the quote reaches HTML only escaped
    assert h.count("<button") == 1 and 'data-fk="opt:q&quot;1:own"' in h
    assert "Write my own answer" in h                  # junk options: only own answer
    h2 = _page_html('msgHtml({key:"x",kind:"whatever",t:1700000000,text:null,who:"you"},'
                    '"coder")')
    assert "<img" not in h2 and "coder, " in h2        # unknown kinds read as the agent side
    h3 = _page_html('msgHtml({key:"s",kind:"share_in",t:1700000000,who:"<img src=x>",'
                    'text:"ok",cut:false,state:"undelivered",reason:"<b>gone</b>"},'
                    '"coder")')
    assert "&lt;img src=x&gt; shared with this agent" in h3
    assert "<b>gone</b>" not in h3 and "&lt;b&gt;gone&lt;/b&gt;" in h3


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_thread_html_survives_junk_answers():
    """items is not a list, total is a string, name is missing: the head counts the
    items it has, the log still renders, and nothing throws on a thread the viewer
    answered oddly."""
    h = _page_html('KEY_OK=true;threads["j"]={"can_send":true,"items":"nope","total":"x"};'
                   'threadHtml("j","coder")')
    assert "No messages yet" in h and "data-slot=\"composer\"" in h
    assert h.count("<button") == h.count('data-fk="')


def test_thread_click_listeners_are_delegated_and_gated():
    """The thread's two controls ride the page's one document listener each:
    Messages picks (or clears, on the second click) through the same delegated
    listener as the desks, and Show full asks /api/thread for its one item
    (?full=, the key encoded), replacing that item in the cached thread -- and a
    403 there retires the key like every other read."""
    text = page_text()
    assert text.count('closest("button.m-open")') == 1
    assert text.count('closest("button.m-full")') == 1
    at = text.index('closest("button.m-full")')
    seg = text[at:text.index("var app=document.getElementById", at)]
    for need in ('"?full="', "encodeURIComponent", "threads[address]",
                 "items[i].text=it.text", "dropKey()", "paint(lastData,lastId)"):
        assert need in seg, need
    at = text.index('closest("button.m-open")')
    seg = text[at:text.index("/* ---------- the send key", at)]
    assert "selectAgent(a===sel?null:a,false)" in seg


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_single_shot_rows_address_their_desk_by_the_bare_run_id():
    """A coder loop's and a single agent's row carries unit "coder"/"agent" but its
    desk address is the bare run id -- the Messages button must sit on the key the
    msg flags arrive under, not on "id/coder", or the loop's row gets no button."""
    h = _page_html('overview([{id:"ab12cd34ef56",kind:"until-done",state:"running",'
                   '"title":"t","round":{"n":2},"activity":{"state":"thinking"},'
                   '"msg":{"ab12cd34ef56":{"inbox":true,"open_q":null,"replies":[]}}}])')
    assert 'class="m-open" data-sel="ab12cd34ef56"' in h
    assert 'data-sel="ab12cd34ef56/coder"' not in h
    h = _page_html('overview([{id:"cccccccccccc",kind:"agent",state:"running",'
                   '"title":"t","activity":{"state":"thinking"},'
                   '"msg":{"cccccccccccc":{"inbox":true,"open_q":"q","replies":[]}}}])')
    assert 'class="m-open" data-sel="cccccccccccc"' in h and "asks you" in h


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_mark_seen_reads_the_detail_answer_too():
    """The overview hands markThreadSeen a {runs:[...]} answer; the run page hands
    it the run itself (what /api/run/<id> answered): both shapes find the msg
    flags and mark this address's replies read."""
    assert _page_true('(function(){lastData={id:"ab12cd34ef56",kind:"swarm",'
      '"msg":{"ab12cd34ef56":{"inbox":true,"replies":["d1","d2"]}}};'
      'markThreadSeen("ab12cd34ef56");'
      'return OFFICE_MEM.seen.d1===1&&OFFICE_MEM.seen.d2===1;})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_a_full_thread_stays_balanced_and_counts_its_messages():
    """The server caps a thread at its own window; a page handed 300 items renders
    them all, says "300 messages" once in the head, and still closes every box it
    opened -- the poll repaints this without tearing the card apart."""
    h = _page_html('(function(){var items=[],i;for(i=0;i<300;i++)items.push('
      '{key:"note:n"+i,kind:"note",id:"n"+i,t:1700000000+i,who:i%2?"main":"you",'
      '"text":"m"+i,cut:false,state:"delivered",state_t:1700000001+i});'
      'KEY_OK=true;threads["b"]={can_send:true,why:null,items:items};'
      'return threadHtml("b","coder");})()')
    assert ">300 messages<" in h
    assert h.count("<div") == h.count("</div>")
    assert h.count("data-slot=\"composer\"") == 1


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_quoted_names_and_addresses_reach_html_only_escaped():
    """Names and addresses are DATA: a unit name with a quote and a tag must not be
    able to break out of the head, the aria-label or the data-thread attribute."""
    h = _page_html('KEY_OK=true;threads["q"]={"can_send":false,'
                   '"why":"messaging off","items":[]};'
                   'threadHtml("a/b\\"c","n\\"ame<svg>")')
    assert 'data-thread="a/b&quot;c"' in h
    assert 'Messages with n&quot;ame&lt;svg&gt;' in h
    assert '<svg' not in h and '"ame' not in h
    assert h.count("<div") == h.count("</div>")


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_a_note_that_answered_a_question_says_so():
    """The third suffix: a sent note that was the answer to the agent's question
    carries ", answered the question" on its who line beside the sender's name."""
    h = _page_html('msgHtml({key:"note:n9",kind:"note",id:"n9",t:1700000000,'
                   '"who":"you","text":"use csv","cut":false,"answers":"q7"},'
                   '"coder")')
    assert "You, " in h and ", answered the question" in h


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_threads_survive_the_section_splitter():
    """The poll swaps by data-sec sections and gives up if one does not parse: a
    thread inside a run card, and the detail's data-sec="thread", must both keep
    the splitter whole -- a stray </div> in the thread would close the card over
    in the DOM and silently force (or fake) every later section's rebuild."""
    # the overview: the thread sits inside the run's section, under its rows
    assert _page_true('(function(){KEY_OK=true;sel="ab12cd34ef56/alpha";'
      'threads["ab12cd34ef56/alpha"]={can_send:false,why:"finished",items:['
      '{key:"note:n1",kind:"note",id:"n1",t:1700000000,who:"main","text":"x <b>bold</b>",'
      'cut:false,state:"queued"}]};'
      'var h=topbar(1)+overview([{id:"ab12cd34ef56",kind:"swarm",state:"running",'
      'title:"t",progress:.2,start:Date.now()/1000-5,'
      'units:{alpha:{state:"running",role:"coder"}},'
      'msg:{"ab12cd34ef56/alpha":{inbox:true,open_q:null,replies:[]}}}]);'
      'var s=splitSecs(h);'
      'return !!s&&h.indexOf("Messages with alpha")>0&&h.indexOf("has finished")>0&&'
      'h.indexOf("queued")>0&&h.indexOf("<b>bold</b>")<0;})()')
    # the detail: the thread IS its own section -- the splitter must find it, whole
    assert _page_true('(function(){KEY_OK=true;sel="ab12cd34ef56";'
      'threads["ab12cd34ef56"]={can_send:true,why:null,items:['
      '{key:"ask:a1",kind:"ask",id:"a1",t:1700000000,who:"you","text":"how? \\"q\\" & <b>x</b>",'
      'cut:true,state:"delivered",state_t:1700000001,reply:"waiting"}]};'
      'var r={id:"ab12cd34ef56",kind:"until-done",state:"running",title:"t",'
      'start:Date.now()/1000-30,elapsed:30,progress:.5,activity:{state:"thinking"}};'
      'var h=topbar(1)+detail(r);var s=splitSecs(h);'
      'return !!s&&s.list.some(function(x){return x.k==="thread";})&&'
      's.map.thread.indexOf("data-slot=\\"composer\\"")>0&&'
      's.map.thread.indexOf("<b>x")<0&&s.map.thread.indexOf("&lt;b&gt;")>0&&'
      's.map.thread.indexOf("Show full")>0;})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_take_key_rewrites_the_url_and_sends_the_header():
    """The URL is the history the person shares: with a key in the hash the tab
    asks for replaceState of the pathname plus the run id alone (key-only links
    fall back to the bare pathname). A tab that comes back with no hash but a
    stored key re-authenticates with it, POSTing JSON to /api/auth with the key
    in the X-Qwen-Watch-Key header; the thread fetch puts the key in the same
    header and encodes the address for the route."""
    assert _page_true('(function(){global.location={hash:"#ab12cd34ef56&key=' + K32 +
      '",pathname:"/x"};'
      'var urls=[];global.history={replaceState:function(a,b,u){urls.push(u)}};'
      'takeKeyFromHash();'
      'location.hash="#key=' + K32 + '";takeKeyFromHash();'
      'return KEY==="' + K32 + '"&&urls.join("|")==="/x#ab12cd34ef56|/x";})()')
    assert _page_true('(function(){global.location={hash:"",pathname:"/"};'
      'sessionStorage.setItem("qwen-watch-key","' + K32 + '");'
      'var calls=[];global.fetch=function(p,o){calls.push([p,o]);'
      'return {then:function(){return this},catch:function(){return this}}};'
      'takeKeyFromHash();'
      'return KEY==="' + K32 + '"&&calls.length===1&&calls[0][0]==="/api/auth"&&'
      'calls[0][1].method==="POST"&&'
      'calls[0][1].headers["X-Qwen-Watch-Key"]==="' + K32 + '"&&'
      'calls[0][1].headers["Content-Type"]==="application/json";})()')
    assert _page_true('(function(){KEY_OK=true;'
      'var calls=[];global.fetch=function(p,o){calls.push([p,o]);'
      'return {then:function(){return this},catch:function(){return this}}};'
      'fetchThread("ab12cd34ef56/ü");'
      'return calls.length===1&&calls[0][0]==="/api/thread/ab12cd34ef56/%C3%BC"&&'
      'calls[0][1].cache==="no-store";})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_clearing_the_pick_and_marking_without_data():
    """A second click closes the thread: the pick clears to null, its stored line
    goes with it, and a scene pick of nothing asks the viewer for nothing;
    markThreadSeen without any fetched answer simply does nothing."""
    assert _page_true('(function(){sel="ab12cd34ef56/alpha";'
      'sessionStorage.setItem("qwen-watch-sel",sel);'
      'selectAgent(null,false);'
      'return sel===null&&sessionStorage.getItem("qwen-watch-sel")===null;})()')
    assert _page_true('(function(){lastData=null;'
      'markThreadSeen("ab12cd34ef56/alpha");return true;})()')
    # no answer to read, and the address is not among the runs that are
    assert _page_true('(function(){lastData={runs:[{id:"cccccccccccc"}]};'
      'markThreadSeen("ab12cd34ef56/alpha");return true;})()')


# ------------------------------------------- task 12: messages that move

@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_new_flights_skip_seen_and_before_load():
    """What the feed is NOT: the keys this tab has already animated, and every
    event stamped before the page loaded (LOAD_T) -- messages from before the
    page was open never replay. What is left keeps the feed's own order."""
    base = 'var L=[{key:"a",t:10},{key:"b",t:20},{key:"c",t:30}];'
    assert _page_true(base + 'var f=newFlights(L,{b:1},15);'
                            'f.length===1&&f[0].key==="c"')
    assert _page_true(base +
                      'newFlights(L,{},15).map(function(e){return e.key;}).join()==="b,c"')
    assert _page_true(base + 'newFlights(L,{a:1,b:1,c:1},0).length===0')
    assert _page_true(base + 'newFlights(L,{},31).length===0')
    assert _page_true('newFlights(null,{},0).length===0&&newFlights([],{},0).length===0')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_plan_flights_batches_over_five():
    """Six in one room is ONE "+6" batch; five are five flights of their own;
    the runs keep their first-seen order and the events their order within
    a run, and an empty or junk list plans nothing."""
    assert _page_true(
        'function evs(r,n){var a=[],i;for(i=0;i<n;i++)a.push({key:r+i,run:r,t:i});'
        'return a;}'
        'var p=planFlights(evs("R",6).concat(evs("S",2)));'
        'var q=planFlights(evs("S",1).concat(evs("R",6)));'
        'p.length===3&&p[0].batch===6&&p[0].run==="R"&&p[0].ev===undefined&&'
        'p[1].batch===undefined&&p[1].ev.key==="S0"&&p[2].ev.key==="S1"&&'
        'planFlights(evs("R",5)).length===5&&'
        'planFlights(evs("R",5)).every(function(x){return !!x.ev;})&&'
        'planFlights(evs("R",6)).every(function(x){return x.batch===6&&x.run==="R";})&&'
        'q.length===2&&q[0].ev&&q[0].ev.key==="S0"&&q[1].batch===6&&q[1].run==="R"&&'
        'planFlights([]).length===0&&planFlights(null).length===0')


def test_bubble_text_cut_at_60_and_text_node():
    """A bubble is built from nodes, never from HTML: the "who: " in a <b> made
    with textContent, the words appended as a text node, the cut at 58 plus the
    ellipsis for anything past 60 -- the desk bubble and the mailbox bubble
    alike, both fading at 4000 ms and gone at 4500."""
    for name in ("say", "sayMail"):
        src = _page_fn(name)
        for need in ("textContent", "createTextNode", '"…"', "length>60",
                     "slice(0,58)", '"o-say"', "4000", "4500"):
            assert need in src, (name, need)
        assert "innerHTML" not in src, name


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_flown_store_wrapped_and_capped():
    """The already-animated keys live in sessionStorage under qwen-watch-flown
    as a JSON array, newest last, cut to the last FLOWN_MAX -- every access
    wrapped, so a browser that refuses storage still plays each event once from
    its in-memory copy, and a long-open tab never grows the list forever."""
    fn = _page_fn("markFlown")
    for need in ("try{", "FLOWN_KEY", "FLOWN_MAX"):
        assert need in fn, need
    assert "qwen-watch-flown" in page_text()
    assert _page_true('markFlown(["x"]),!!flownSet().x')
    assert _page_true(
        '(function(){var a=[],i;for(i=0;i<600;i++)a.push("k"+i);'
        'markFlown(a);var s=flownSet();'
        'return !s.k0&&!!s.k599&&'
        'JSON.parse(sessionStorage.getItem("qwen-watch-flown")).length===FLOWN_MAX;})()')
    assert _page_true(
        '(function(){sessionStorage.getItem=function(){throw new Error("no")};'
        'sessionStorage.setItem=function(){throw new Error("no")};'
        'markFlown(["q"]);return !!flownSet().q;})()')
    # junk parked in the store parses to nothing and is simply replaced,
    # and a key marked twice within one call is stored once, at the end
    assert _page_true(
        '(function(){sessionStorage.setItem("qwen-watch-flown","{not json");'
        'var junk=flownSet();markFlown(["m","n","m"]);'
        'return !junk.m&&!!flownSet().m&&'
        'JSON.parse(sessionStorage.getItem("qwen-watch-flown")).join()==="n,m";})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_still_mode_never_flies():
    """Paused or calm: no flight is ever made -- the receiving desk blinks and
    the landing happens on the spot (under the stub matchMedia is missing, so
    the still half goes through the page's own pause, and the reduced-motion
    half through a stubbed matchMedia). The mailbox blinks the tube's flash."""
    fn = _page_fn("fly")
    for need in ("getStill()", "reducedMotion()", "blinkDesk("):
        assert need in fn, need
    assert _page_true(
        'setStill(true);var landed=0;'
        'fly("tube","mail","k",function(){landed++});'
        'landed===1&&flights.length===0')
    assert _page_true(
        '(function(){global.matchMedia=function(){return {matches:true}};'
        'var landed=0;fly("env","a","b",function(){landed++});'
        'return landed===1&&flights.length===0;})()')
    assert _page_true('blinkDesk("mail"),mailFlash===8')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_flights_fetched_only_with_key():
    """No key, no feed request (this tab simply animates nothing); with one,
    GET /api/flights carries the send key in its header, caches nothing, and a
    403 retires the key the way every other read does. render() asks on every
    successful poll."""
    fn = _page_fn("fetchFlights")
    for need in ("KEY_OK", "/api/flights", "X-Qwen-Watch-Key", "dropKey()",
                 "newFlights(", "flownSet(", "LOAD_T", "markFlown(", "planFlights("):
        assert need in fn, need
    assert "fetchFlights()" in _page_fn("render")
    assert _page_true(
        '(function(){var n=0;global.fetch=function(){n++;'
        'return {then:function(){return this},catch:function(){return this}}};'
        'fetchFlights();return n===0;})()')
    assert _page_true(
        '(function(){KEY_OK=true;KEY="' + K32 + '";var at=null;'
        'global.fetch=function(p,o){at=[p,o.headers["X-Qwen-Watch-Key"],o.cache];'
        'return {then:function(){return this},catch:function(){return this}}};'
        'fetchFlights();'
        'return at[0]==="/api/flights"&&at[1]==="' + K32 + '"&&at[2]==="no-store";})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_play_plan_routes_each_kind_and_batches():
    """The plan's routes: a share arcs the envelope desk to desk (the bubble
    names the sender), a note or ask rides the tube out of the mailbox ("You"
    for you, "Main" for main), a reply or question rides it back; an event
    whose desk the current layout does not seat is skipped, and so is a batch
    for a run with no room; six of one run land as one "+6 messages" bubble
    and blink every desk of the room."""
    assert _page_true(
        '(function(){'
        'OL={S:2,rooms:[{x:22,w:120}],slots:{"r/a":{x:50},"r/b":{x:90}}};'
        'OROOMS=[{id:"r",title:"t",kind:"swarm",more:0,'
        'desks:[{key:"r/a"},{key:"r/b"}]}];'
        'var calls=[],blinks=[];'
        'fly=function(kind,from,to,onLand){calls.push([kind,from,to]);'
        'onLand&&onLand();};'
        'say=function(k,w,t){calls.push(["say",k,w,t]);};'
        'sayMail=function(w,t){calls.push(["sayMail",w,t]);};'
        'blinkDesk=function(k){blinks.push(k);};'
        'playPlan([{ev:{key:"s1",run:"r",kind:"share",from:"a",to:"b",text:"x"}},'
        '{ev:{key:"n1",run:"r",kind:"note",from:"you",to:"a",text:"hi"}},'
        '{ev:{key:"a1",run:"r",kind:"ask",from:"main",to:"b",text:"how"}},'
        '{ev:{key:"r1",run:"r",kind:"reply",from:"a",to:"you",text:"done"}},'
        '{ev:{key:"q1",run:"r",kind:"question",from:"b",to:"main",text:"which"}},'
        '{ev:{key:"z1",run:"r",kind:"note",from:"you",to:"z",text:"no desk"}},'
        '{ev:{key:"w1",run:"x",kind:"share",from:"p",to:"q",text:"no room"}},'
        '{batch:6,run:"r"},{batch:3,run:"nope"}]);'
        'return calls.join("|")==='
        '"env,r/a,r/b|say,r/b,a,x|tube,mail,r/a|say,r/a,You,hi|'
        'tube,mail,r/b|say,r/b,Main,how|tube,r/a,mail|sayMail,a,done|'
        'tube,r/b,mail|sayMail,b,which|sayMail,+6,messages"&&'
        'blinks.join(",")==="r/a,r/b"&&flights.length===0;})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_say_builds_its_bubble_from_nodes():
    """Hanging the bubble on the scene: the <b> "who: " plus a text node for
    the words, the >60 cut at 58 with the ellipsis, the desk bubble over its
    slot and the mailbox one at its own place, a desk the layout does not
    know gets nothing -- and the timeouts fade it at 4000 ms and remove it
    at 4500."""
    assert _page_true(
        '(function(){'
        'OL={S:2,rooms:[],slots:{k:{x:40}}};'
        'function nd(){return {children:[],style:{},classList:{names:[],'
        'add:function(n){this.names.push(n);}},'
        'appendChild:function(c){this.children.push(c);c.parentNode=this;return c;},'
        'remove:function(){var p=this.parentNode;if(p){var i=p.children.indexOf(this);'
        'if(i>=0)p.children.splice(i,1);}}};}'
        'document.createElement=function(){return nd();};'
        'document.createTextNode=function(s){return {text:s};};'
        'var ts=[];global.setTimeout=function(f,ms){ts.push([ms,f]);return 0};'
        'SCENE=nd();'
        'var cut="a",i;for(i=0;i<70;i++)cut+="a";'
        'say("k","coder","short words");'
        'say("nope","x","y");'
        'say("k","coder",cut);'
        'sayMail("+3","messages");'
        'var kids=SCENE.children;'
        'if(!(kids.length===3&&kids[0].className==="o-say"&&'
        'kids[0].style.left==="106px"&&kids[0].style.top==="58px"&&'
        'kids[0].children[0].textContent==="coder: "&&'
        'kids[0].children[1].text==="short words"&&'
        'kids[1].children[0].textContent==="coder: "&&'
        'kids[1].children[1].text.length===59&&'
        'kids[1].children[1].text.slice(0,58)===cut.slice(0,58)&&'
        'kids[1].children[1].text.charAt(58)==="…"&&'
        'kids[2].children[0].textContent==="+3: "&&'
        'kids[2].style.left==="100px"&&kids[2].style.top==="52px"))return false;'
        'ts[0][1]();'                                # fade fires at 4000 ms
        'if(kids[0].classList.names.join()!=="fade")return false;'
        'ts[1][1]();'                                # remove fires at 4500 ms
        'return SCENE.children.length===2;})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_a_flight_flies_then_lands_on_the_frame_loop():
    """With a requestAnimationFrame the fleet lands on the frame after its
    time is up -- every flight joins the ONE chain, frames redraw while
    anything is in the air, and the chain stops itself when the last lands;
    a browser without rAF gets every flight landed at once instead."""
    assert _page_true(
        '(function(){'
        'OL={S:2,rooms:[],slots:{a:{x:50},b:{x:90}}};'
        'var q=[],t0=1700000000000;Date.now=function(){return t0};'
        'global.requestAnimationFrame=function(f){q.push(f);return q.length};'
        'var landed=0;fly("env","a","b",function(){landed++});'
        'fly("env","a","b",function(){landed++});'
        'var flying=flights.length===2&&landed===0&&q.length===1;'
        't0+=500;q.shift()();'                                # mid arc: still flying
        'flying=flying&&landed===0&&flights.length===2&&q.length===1;'
        't0+=700;q.shift()();'                                # 1200 past 1100: both down
        'var stopped=flying&&landed===2&&flights.length===0&&q.length===0;'
        'fly("env","a","b",function(){});'                    # a new flight restarts it
        'return stopped&&flights.length===1&&q.length===1;})()')
    # no rAF at all: fly pushes nothing that outlives the call
    assert _page_true(
        '(function(){OL={S:2,rooms:[],slots:{k:{x:40}}};var landed=0;'
        'fly("tube","mail","k",function(){landed++});'
        'return landed===1&&flights.length===0;})()')
    # a landing that throws cannot strand the fleet or the busy flag
    assert _page_true(
        '(function(){OL={S:2,rooms:[],slots:{a:{x:50},b:{x:90}}};'
        'var q=[],t0=1700000000000;Date.now=function(){return t0};'
        'global.requestAnimationFrame=function(f){q.push(f);return q.length};'
        'var landed=0;fly("env","a","b",function(){throw new Error("boom")});'
        'fly("env","a","b",function(){landed++});'
        't0+=1200;try{q.shift()();}catch(e){}'            # the boom lands last
        'var drained=flights.length===0&&landed===1&&q.length===0;'
        'fly("env","a","b",function(){});'                 # and a new chain still starts
        'return drained&&flights.length===1&&q.length===1;})()')
    # a system clock wound back rebases: the flight freezes, then still lands
    assert _page_true(
        '(function(){OL={S:2,rooms:[],slots:{a:{x:50},b:{x:90}}};'
        'var q=[],t0=1700000000000;Date.now=function(){return t0};'
        'global.requestAnimationFrame=function(f){q.push(f);return q.length};'
        'var landed=0;fly("env","a","b",function(){landed++});'
        't0-=60000;q.shift()();'                           # a minute back: frozen at start
        'var frozen=flights.length===1&&landed===0&&q.length===1;'
        't0+=2000;q.shift()();'                            # 2 s on the rebased clock: down
        'return frozen&&landed===1&&flights.length===0;})()')


def test_draw_scene_draws_flights_last():
    """The pixels: drawScene paints every flight over the finished room, the
    brass capsule for the tube and the paper envelope for the arc -- and the
    batch capsule carries its small "+" mark."""
    ds = _page_fn("drawScene")
    assert "drawFlight(" in ds
    df = _page_fn("drawFlight")
    for need in ('"pipe-lo"', '"pipe-hi"', '"paper-env"', "along(", "plus", "Math.round"):
        assert need in df, need
    assert "innerHTML" not in df


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_flight_key_names_desks_and_solo_runs():
    """The name -> scene key of an event's side: you/main is the mailbox; a run
    whose layout seats exactly one desk under the bare run id (the coder loop,
    the single agent) is that key; every other desk is run/name -- and a side
    naming nothing keys null, so its event skips."""
    assert _page_true(
        '(function(){'
        'OL={S:2,rooms:[],slots:{"ab12cd34ef56":{x:50},"sw12cd34ef56/u":{x:90}}};'
        'return flightKey({run:"ab12cd34ef56",from:"coder"},"from")==="ab12cd34ef56"&&'
        'flightKey({run:"sw12cd34ef56",to:"u"},"to")==="sw12cd34ef56/u"&&'
        'flightKey({run:"sw12cd34ef56",to:"you"},"to")==="mail"&&'
        'flightKey({run:"sw12cd34ef56",from:"main"},"from")==="mail"&&'
        'flightKey({run:"sw12cd34ef56"},"to")===null&&'
        'flightKey({from:"coder"},"from")===null&&'
        'flightKnown("mail")&&flightKnown("ab12cd34ef56")&&'
        '!flightKnown("ab12cd34ef56/coder")&&!flightKnown(null);})()')


# ------------------------------------------- task 13: send from the page

def _composer_table():
    """The one table of what each mode shows."""
    text = page_text()
    at = text.index("var COMPOSER_MODES=")
    return text[at:text.index("\n};", at)]


def _composer_src():
    """The send box's own code, as written: the kept node, the mode switch, the
    enable rule, the send, the ask's one-second listen and the option handler."""
    return "".join(_page_fn(n) for n in
                   ("composerNode", "setComposerMode", "composerSteer",
                    "composerEnable", "sendFromComposer", "pollAsk", "optionClick"))


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_composer_is_a_kept_node_not_html():
    """The box is one DOM node built by calls and kept across the swap -- never a
    re-rendered string (that would drop the draft, the caret and the focus every
    2.5 s); every word it carries goes in through textContent. The thread's HTML
    leaves only the empty slot the kept node is grafted into."""
    src = _page_fn("composerNode")
    for need in ("createElement", 'keepAlive("composer"', "textContent"):
        assert need in src, need
    assert "innerHTML" not in src
    h = _page_html(_thread_expr())
    assert 'data-slot="composer"' in h
    assert "<textarea" not in h
    # and the kept node really goes back into the slot the poll rebuilt (once --
    # a second fillSlots must not clone or re-append it)
    assert _page_true(_MINI_DOM + '''
      (function(){
      var a=composerNode("r1/coder","coder");
      var el={children:[],parentNode:null,
        getAttribute:function(k){return k==="data-slot"?"composer":null;},
        appendChild:function(c){this.children.push(c);c.parentNode=this;return c;}};
      app={querySelectorAll:function(){return [el];}};
      fillSlots();
      var once=el.children.length===1&&el.children[0]===a;
      fillSlots();
      return once&&el.children.length===1;})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_focus_and_caret_survive_the_swap():
    """The textarea, the mode dropdown and the button carry data-fk (compose:text,
    compose:mode, compose:send, compose:cancel); focusKey() records the caret
    inside a focused textarea and refocus() puts the selection back with the
    focus -- the exact path paint() takes every poll through swap()'s fillSlots."""
    src = _page_fn("composerNode")
    for need in ("compose:text", "compose:mode", "compose:send"):
        assert need in src, need
    assert _page_true(
        '(function(){'
        'document.activeElement={tagName:"TEXTAREA",hasAttribute:function(){return true},'
        'getAttribute:function(){return "compose:text"},selectionStart:3,selectionEnd:5};'
        'var k=focusKey();'
        'if(!(k&&k.v==="compose:text"&&k.s0===3&&k.s1===5))return false;'
        'var rec=[];'
        'app={querySelectorAll:function(){return ['
        '{getAttribute:function(){return "compose:text"},'
        'focus:function(o){rec.push(["focus",o])},'
        'setSelectionRange:function(a,b){rec.push(["range",a,b])}}]}};'
        'refocus(k);'
        'return rec.length===2&&rec[0][0]==="focus"&&rec[0][1].preventScroll===true&&'
        'rec[1][0]==="range"&&rec[1][1]===3&&rec[1][2]===5;})()')
    # a focused button (no caret recorded) is found and focused -- not selection-restored
    assert _page_true(
        '(function(){'
        'document.activeElement={tagName:"BUTTON",hasAttribute:function(){return true},'
        'getAttribute:function(){return "compose:send"}};'
        'var k=focusKey();'
        'if(!(k&&k.v==="compose:send"&&k.s0===undefined))return false;'
        'var n=0;'
        'app={querySelectorAll:function(){return ['
        '{getAttribute:function(){return "compose:send"},focus:function(){n++}}]}};'
        'refocus(k);return n===1;})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_composer_copy_and_limits():
    """The box says what it does and holds the server's limits: one dropdown
    (Ask, Note, Steer now) and one button that names the action, a hint per mode,
    an answer mode with its mode line and Cancel, and the count against the 8000
    the textarea itself caps."""
    src = _composer_src()
    for need in ("Send note", "Ask", "Stop & steer", "Send answer", "Steer now",
                 "How to send", "Answering the question above.", "Cancel",
                 "/ 8000", "maxLength=8000", "Your answer to ",
                 "Ask a question. It is answered on the side; ", " keeps working.",
                 "Write a note to ", " what to do instead.",
                 "Answered on the side in seconds; the agent keeps working and "
                 "won't see it.",
                 "The agent reads it at its next step.",
                 "Stops what the agent is doing right now and hands it this note."):
        assert need in page_text() and need in src + _composer_table(), need


def test_post_json_sends_key_header():
    """Every POST rides the send key in its X-Qwen-Watch-Key header and JSON in
    its body, caches nothing, and a 403 retires the key on the spot."""
    pj = _page_fn("postJson")
    for need in ("X-Qwen-Watch-Key", "application/json", '"POST"', "dropKey()"):
        assert need in pj, need


def test_pending_ask_polls_one_second_and_gives_up_label():
    """An ask is listened for once a second until its thread item says answered
    or ended; the ten-minute verdict stays the thread timer's own words."""
    pa = _page_fn("pollAsk")
    for need in ("1000", "answered", "ended"):
        assert need in pa, need
    assert "no reply yet, still listening" in page_text()


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_answer_mode_from_option():
    """An option button (and Write my own answer) turns the kept box into an
    answer box for that very question, the option's own words as the draft, the
    caret at its end; a click outside this agent's thread or without a box does
    nothing at all."""
    assert "function setComposerMode(" in page_text()
    oc = _page_fn("optionClick")
    assert "data-opt" in oc
    assert 'setComposerMode("answer"' in oc
    assert _page_true(_MINI_DOM + '''
      (function(){
      sel="r1/coder";KEY_OK=true;
      var a=composerNode("r1/coder","coder");
      function ev(opt,q,addr){
        var b={getAttribute:function(k){return k==="data-opt"?opt:(k==="data-q"?q:null);}};
        var w={getAttribute:function(k){return k==="data-thread"?addr:null;}};
        return {target:{closest:function(s){return s.indexOf("m-opt")>=0?b:w;}}};}
      optionClick(ev("A","q1","r1/coder"));                   // the option's words
      if(!(cMode==="answer"&&cQ==="q1"&&a._ta.value==="A"&&
           a._ta._focused===true&&a._ta._selr&&
           a._ta._selr[0]===1&&a._ta._selr[1]===1))return false;
      optionClick(ev("","q1","r1/coder"));                    // own answer: blank
      if(!(cMode==="answer"&&a._ta.value===""))return false;
      optionClick(ev("\U0001F44D\U0001F44D","q1","r1/coder"));  // surrogate pairs:
      if(!(a._ta.value==="\U0001F44D\U0001F44D"&&
           a._ta._selr[0]===4&&a._ta._selr[1]===4))return false;   // caret at the end
      setComposerMode("note");a._ta.value="draft kept";
      optionClick(ev("nope","q9","other/x"));                 // another thread: no touch
      if(!(cMode==="note"&&a._ta.value==="draft kept"))return false;
      COMPOSER=null;
      optionClick(ev("A","q1","r1/coder"));                   // no box at all: no throw
      return cMode==="note";})()''')


def test_send_errors_shown_as_text():
    """The two POST paths and their refusals: the viewer's own words reach the
    m-err line through textContent (data, never markup), and the draft stays put."""
    sf = _page_fn("sendFromComposer")
    assert "m-err" in sf and "textContent" in sf
    assert "/api/answer" in sf and "/api/send" in sf


# a mini DOM just rich enough to build and drive the kept composer node: children,
# attributes, stored event handlers (so a test can fire input/keydown/click/submit)
_MINI_DOM = '''
function _nd(tag){return {tag:tag,children:[],attrs:{},style:{},value:"",
  placeholder:"",textContent:"",disabled:false,hidden:false,className:"",
  parentNode:null,firstChild:null,
  appendChild:function(c){this.children.push(c);this.firstChild=this.children[0];
    c.parentNode=this;return c;},
  removeChild:function(c){var i=this.children.indexOf(c);
    if(i>=0)this.children.splice(i,1);this.firstChild=this.children[0]||null;
    return c;},
  insertBefore:function(c,ref){var i=this.children.indexOf(ref);
    this.children.splice(i<0?this.children.length:i,0,c);
    this.firstChild=this.children[0];return c;},
  setAttribute:function(k,v){this.attrs[k]=String(v);},
  getAttribute:function(k){return this.attrs[k]===undefined?null:this.attrs[k];},
  addEventListener:function(t,fn){(this._h=this._h||{})[t]=fn;},
  focus:function(){this._focused=true;},
  setSelectionRange:function(a,b){this._selr=[a,b];},
  contains:function(n){var found=!!n&&this===n;
    (function w(m){for(var i=0;i<m.children.length&&!found;i++){
      var k=m.children[i];if(k===n)found=true;else w(k);}})(this);return found;},
  querySelector:function(s){var cls=s.charAt(0)==="."?s.slice(1):"",found=null;
    (function w(n){for(var i=0;i<n.children.length&&!found;i++){
      var k=n.children[i];if(k.className===cls)found=k;else w(k);}})(this);
    return found;}};}
document.createElement=function(tag){return _nd(tag);};
'''

# the send path's stubs: every POST is recorded and left pending (pr[i]._f lands
# it), what the screen reader is told lands in said
_SEND_STUB = '''
var calls=[],pr=[],said=[];
postJson=function(p,b){calls.push([p,b]);var o={};
  o.then=function(f,r){o._f=f;o._r=r;return o;};pr.push(o);return o;};
flyFromMail=function(){};fetchThread=function(){};say=function(){};
srSay=function(m){said.push(m);};pollAsk=function(){};
var OK200={status:200,data:{ok:true,id:"n1",state:"queued",answered:null}};
function pick(f,v){f._sel.value=v;f._sel._h.change();}
function type(f,t){f._ta.value=t;f._ta._h.input();}
function chord(f){f._ta._h.keydown({key:"Enter",ctrlKey:true,preventDefault:function(){}});}
'''


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_composer_is_a_kept_node_and_switches_modes():
    """Driven under a mini DOM: one node per address (the same address reuses it,
    another builds a fresh empty one in Ask mode), one dropdown and one button
    whose word, class, placeholder and hint follow the mode, answer mode behind
    its mode line with the dropdown hidden, and the count and the disabled button
    follow the box."""
    assert _page_true(_MINI_DOM + '''
      (function(){
      var a=composerNode("r1/coder","coder");
      var ok=KEPT["composer"]===a&&a.tag==="form"&&a.noValidate===true&&
        a.attrs["data-addr"]==="r1/coder"&&composerNode("r1/coder","coder")===a&&
        a.children[0].className==="sr-only"&&
        a.children[0].textContent==="Message to coder"&&
        a.children[1].tag==="textarea"&&a.children[1].maxLength===8000&&
        a.children[1].attrs["data-fk"]==="compose:text"&&
        a.children[2].className==="m-bar"&&
        a.children[3].className==="m-hint"&&
        a.children[4].className==="m-err"&&a.children[4].attrs.role==="alert";
      var bar=a.children[2],sl=bar.children[0],cnt=bar.children[1],
          b=bar.children[2],hint=a.children[3];
      ok=ok&&bar.children.length===3&&sl.tag==="select"&&sl.value==="ask"&&
        sl.attrs["aria-label"]==="How to send"&&sl.attrs["data-fk"]==="compose:mode"&&
        sl.attrs["aria-describedby"]===hint.id&&!!hint.id&&
        sl.children.map(function(o){return o.value;}).join()==="ask,note,steer"&&
        sl.children[0].textContent==="Ask"&&sl.children[1].textContent==="Note"&&
        sl.children[2].disabled===true&&            // no steer data yet
        cnt.textContent==="0 / 8000"&&
        b.tag==="button"&&b.type==="submit"&&b.attrs["data-fk"]==="compose:send"&&
        b.textContent==="Ask"&&b.className==="m-btn primary"&&b.disabled===true&&
        a._ta.placeholder==="Ask a question. It is answered on the side; coder keeps working."&&
        hint.textContent==="Answered on the side in seconds; the agent keeps working and won't see it.";
      a._ta.value="hi";a._ta._h.input();
      ok=ok&&cnt.textContent==="2 / 8000"&&b.disabled===false;
      setComposerMode("note");
      ok=ok&&sl.value==="note"&&b.textContent==="Send note"&&b.className==="m-btn primary"&&
        a._ta.placeholder==="Write a note to coder."&&
        hint.textContent==="The agent reads it at its next step.";
      setComposerMode("steer");
      ok=ok&&sl.value==="steer"&&b.textContent==="Stop & steer"&&
        b.className==="m-btn steer"&&
        a._ta.placeholder==="Tell coder what to do instead."&&
        hint.textContent==="Stops what the agent is doing right now and hands it this note.";
      setComposerMode("answer","q7","Use csv");             // an option was clicked
      var m=a.children[0];
      ok=ok&&m.className==="m-mode"&&
        m.textContent==="Answering the question above."&&
        m.children[0].textContent==="Cancel"&&m.children[0].type==="button"&&
        m.children[0].attrs["data-fk"]==="compose:cancel"&&
        sl.hidden===true&&hint.hidden===true&&hint.textContent===""&&
        a._ta.placeholder==="Your answer to coder"&&a._ta.value==="Use csv"&&
        b.textContent==="Send answer"&&b.className==="m-btn primary"&&
        bar.children.length===3&&cMode==="answer"&&cQ==="q7";
      var c=composerNode("r2/beta","beta");                 // other agent: new, empty
      return ok&&c!==a&&COMPOSER===c&&KEPT["composer"]===c&&c._ta.value===""&&
        cMode==="ask"&&c._sel.value==="ask"&&c._sel.hidden===false&&
        c._send.textContent==="Ask";})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_ctrl_enter_sends_the_selected_mode():
    """Ctrl/Cmd+Enter and the button send the mode the button shows: Ask by
    default and no urgent key, Note a plain note, Steer now an urgent note, an
    answer to /api/answer."""
    assert _page_true(_MINI_DOM + _SEND_STUB + '''
      (function(){
      var a=composerNode("r1/coder","coder");
      composerSteer(a,{left:3,max:5});
      type(a,"  keep me  ");chord(a);
      var b=calls[0][1];
      var ok=calls[0][0]==="/api/send"&&b.kind==="ask"&&!("urgent" in b)&&
        b.address==="r1/coder"&&b.text==="  keep me  ";
      chord(a);                                  // in flight: no second send
      ok=ok&&calls.length===1&&a._send.disabled===true;
      pr[0]._f(OK200);
      pick(a,"note");type(a,"n");a._h.submit({preventDefault:function(){}});
      b=calls[1][1];
      ok=ok&&calls[1][0]==="/api/send"&&b.kind==="note"&&!("urgent" in b);
      pr[1]._f(OK200);
      pick(a,"steer");type(a,"s");chord(a);
      b=calls[2][1];
      ok=ok&&calls[2][0]==="/api/send"&&b.kind==="note"&&b.urgent===true;
      pr[2]._f(OK200);
      setComposerMode("answer","q2","yes please");chord(a);
      b=calls[3][1];
      return ok&&calls[3][0]==="/api/answer"&&b.q==="q2"&&b.text==="yes please"&&
        !("urgent" in b)&&!("kind" in b);})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_mode_resets_only_after_a_successful_send():
    """A 200 takes the box back to Ask, empty; a refusal keeps the mode and every
    word; another agent's box starts at Ask, and a late 200 for the old agent
    leaves the new box's words and mode alone."""
    assert _page_true(_MINI_DOM + _SEND_STUB + '''
      (function(){
      var a=composerNode("r1/coder","coder");
      composerSteer(a,{left:3,max:5});
      pick(a,"steer");type(a,"stop that");chord(a);
      pr[0]._f({status:400,data:{ok:false,error:"no steers left"}});
      var ok=cMode==="steer"&&a._sel.value==="steer"&&a._ta.value==="stop that"&&
        a._send.textContent==="Stop & steer"&&a._err.textContent==="no steers left";
      chord(a);pr[1]._r(new Error("viewer down"));
      ok=ok&&cMode==="steer"&&a._ta.value==="stop that"&&
        calls[1][1].urgent===true;
      chord(a);pr[2]._f(OK200);
      ok=ok&&cMode==="ask"&&a._sel.value==="ask"&&a._ta.value===""&&
        a._send.textContent==="Ask"&&a._err.textContent==="";
      pick(a,"steer");type(a,"again");chord(a);
      var b=composerNode("r2/beta","beta");
      ok=ok&&cMode==="ask"&&b._sel.value==="ask";
      composerSteer(b,{left:5,max:5});pick(b,"note");type(b,"mine");
      var n=said.length;
      pr[3]._f(OK200);
      return ok&&cMode==="note"&&b._ta.value==="mine"&&b._sel.value==="note"&&
        said.length===n;})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_cancel_answer_returns_to_ask_with_the_draft():
    assert _page_true(_MINI_DOM + '''
      (function(){
      var a=composerNode("r1/coder","coder");
      setComposerMode("answer","q7","Use csv");
      if(a._sel.hidden!==true)return false;
      a.children[0].children[0]._h.click();
      return cMode==="ask"&&cQ===null&&a.children[0].tag==="label"&&
        a._sel.hidden===false&&a._sel.value==="ask"&&a._ta.value==="Use csv"&&
        a._send.textContent==="Ask";})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_steer_option_counts_down_and_disables():
    """The option says how many steers are left and says why it is off; a box in
    Steer now whose option goes off falls back to Ask, says so, keeps the text."""
    assert _page_true(_MINI_DOM + _SEND_STUB + '''
      (function(){
      var a=composerNode("r1/coder","coder"),o=a._sel.children[2];
      composerSteer(a,{left:3,max:5});
      var ok=o.textContent==="\\u200bSteer now (3 left)"&&o.disabled===false&&!o.title;
      composerSteer(a,{left:0,max:5});
      ok=ok&&o.textContent==="\\u200bSteer now (0 left)"&&o.disabled===true&&
        o.title==="All 5 steers for this run are used";
      composerSteer(a,{left:0,max:0});
      ok=ok&&o.disabled===true&&o.title==="Steer now is turned off";
      composerSteer(a,null);               // messages cannot be sent: no claim
      ok=ok&&o.disabled===true&&!o.title&&o.textContent==="\\u200bSteer now"&&
        said.length===0&&cMode==="ask";
      composerSteer(a,{left:1,max:5});pick(a,"steer");type(a,"stop");
      composerSteer(a,{left:0,max:5});
      return ok&&cMode==="ask"&&a._sel.value==="ask"&&a._ta.value==="stop"&&
        a._send.textContent==="Ask"&&said[said.length-1]==="Ask selected";})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_paint_keeps_the_steer_option_current_and_never_leaves_it_armed():
    """paint() feeds the option from the thread; a thread that cannot be sent to,
    or another agent being picked, takes an armed Steer now back to Ask."""
    assert _page_true(_MINI_DOM + _SEND_STUB + '''
      (function(){
      swap=function(){};officeModel=function(){return [];};officeUpdate=function(){};
      topbar=function(){return "";};overview=function(){return "";};
      sel="r1/coder";KEY_OK=true;
      var t={name:"coder",can_send:true,steer:{left:2,max:5},items:[]};
      threads[sel]=t;
      function go(){paint({runs:[]},"");}
      go();var a=COMPOSER,o=a._sel.children[2];
      var ok=o.textContent==="\\u200bSteer now (2 left)"&&o.disabled===false;
      pick(a,"steer");type(a,"words");go();
      ok=ok&&cMode==="steer";
      t.can_send=false;t.steer={left:0,max:5};go();
      ok=ok&&cMode==="ask"&&o.disabled===true&&!o.title&&a._ta.value==="words";
      t.can_send=true;t.steer={left:2,max:5};go();pick(a,"steer");
      sel=null;go();                               // unpicked
      ok=ok&&cMode==="ask"&&a._send.textContent==="Ask"&&a._ta.value==="words";
      sel="r1/coder";go();pick(a,"steer");
      sel="r2/beta";go();                          // another, its thread not in yet
      return ok&&cMode==="ask"&&a._sel.value==="ask";})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_mode_change_is_announced():
    assert _page_true(_MINI_DOM + '''
      (function(){
      var sr={textContent:""};
      document.getElementById=function(){return sr;};
      var pr=[];
      postJson=function(){var o={};o.then=function(f){o._f=f;return o;};pr.push(o);return o;};
      flyFromMail=function(){};fetchThread=function(){};pollAsk=function(){};
      var a=composerNode("r1/coder","coder");
      composerSteer(a,{left:3,max:5});
      a._sel._h.mousedown({});a._sel.value="steer";a._sel._h.change();
      var ok=sr.textContent==="Steer now selected"&&a._ta._focused===true;
      a._sel.value="note";a._sel._h.change();
      ok=ok&&sr.textContent==="Note selected";
      a._ta.value="x";a._h.submit({preventDefault:function(){}});
      pr[0]._f({status:200,data:{ok:true,id:"n1"}});
      ok=ok&&sr.textContent==="Ask selected";
      // a reset by switching agents is said too, so the next pick is news again
      a._sel.value="steer";a._sel._h.change();
      var b=composerNode("r2/beta","beta");
      ok=ok&&sr.textContent==="Ask selected"&&cMode==="ask";
      composerSteer(b,{left:3,max:5});b._sel.value="steer";b._sel._h.change();
      setComposerMode("answer","q1","");
      b.children[0].children[0]._h.click();                    // Cancel
      return ok&&sr.textContent==="Ask selected";})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_enter_on_the_dropdown_never_submits():
    """Some browsers submit the form on Enter in a closed select: with Steer now
    picked by the arrow keys that would stop the agent, so a submit that arrives
    with the dropdown focused sends nothing."""
    assert _page_true(_MINI_DOM + _SEND_STUB + '''
      (function(){
      var a=composerNode("r1/coder","coder");
      composerSteer(a,{left:3,max:5});pick(a,"steer");type(a,"stop");
      document.activeElement=a._sel;
      a._h.submit({preventDefault:function(){}});
      var ok=calls.length===0&&a._ta.value==="stop";
      document.activeElement=a._send;
      a._h.submit({preventDefault:function(){}});
      return ok&&calls.length===1&&calls[0][1].urgent===true;})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_typing_on_the_dropdown_picks_nothing():
    """"Steer now" is the one option that starts with s: type-ahead on the focused
    dropdown would arm it mid-sentence, so a typed character is eaten there. Space
    (opens the list), the navigation keys and the browser's shortcuts pass."""
    assert _page_true(_MINI_DOM + '''
      (function(){
      var a=composerNode("r1/coder","coder");
      function eaten(e){var n=0;e.preventDefault=function(){n++;};
        a._sel._h.keydown(e);return n===1;}
      var ok=eaten({key:"s"})&&eaten({key:"S",shiftKey:true})&&eaten({key:"n"})&&
        eaten({key:"?"});
      [" ","Enter","Tab","Escape","ArrowDown","Home","End","PageDown","F5"]
        .forEach(function(k){ok=ok&&!eaten({key:k});});
      return ok&&!eaten({key:"s",ctrlKey:true})&&!eaten({key:"r",metaKey:true})&&
        !eaten({key:"d",altKey:true});})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_type_ahead_cannot_reach_steer_now():
    """In the open list no key reaches the page, and Escape, Tab or a click away
    commit what type-ahead highlighted. So the option's text starts with a
    character nobody types: a zero-width space, which shows nothing."""
    assert _page_true(_MINI_DOM + '''
      (function(){
      var a=composerNode("r1/coder","coder"),o=a._sel.children[2];
      function guarded(){return o.textContent.charCodeAt(0)===0x200b&&
        o.textContent.trim().charCodeAt(0)===0x200b&&
        o.textContent.indexOf("Steer now")===1;}
      var ok=guarded();                          // before any thread data
      composerSteer(a,{left:3,max:5});ok=ok&&guarded();
      composerSteer(a,{left:0,max:5});return ok&&guarded();})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_a_held_ctrl_enter_sends_once():
    """Key repeat must not send again: not the urgent note that just failed, and
    not an empty Ask after one that landed."""
    assert _page_true(_MINI_DOM + _SEND_STUB + '''
      (function(){
      var a=composerNode("r1/coder","coder"),eaten=0;
      composerSteer(a,{left:3,max:5});pick(a,"steer");type(a,"stop");
      function held(){a._ta._h.keydown({key:"Enter",ctrlKey:true,repeat:true,
        preventDefault:function(){eaten++;}});}
      chord(a);pr[0]._f({status:400,data:{ok:false,error:"no"}});
      held();
      var ok=calls.length===1&&eaten===1;
      chord(a);pr[1]._f(OK200);
      held();
      return ok&&calls.length===2&&eaten===2;})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_a_change_from_a_box_left_behind_does_nothing():
    assert _page_true(_MINI_DOM + _SEND_STUB + '''
      (function(){
      var a=composerNode("r1/coder","coder");
      var b=composerNode("r2/beta","beta");
      a._sel.value="note";a._sel._h.mousedown({});a._sel._h.change();
      return cMode==="ask"&&b._sel.value==="ask"&&said.length===0&&
        !a._ta._focused;})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_repaint_waits_while_the_dropdown_is_open():
    """A swap would close the open dropdown: paint() waits after a mousedown or an
    opening key, until change, blur or 15 s."""
    assert _page_true(_MINI_DOM + '''
      (function(){
      var now=1000000,n=0;Date.now=function(){return now;};
      srSay=function(){};swap=function(){n++;};
      officeModel=function(){return [];};officeUpdate=function(){};
      topbar=function(){return "";};overview=function(){return "";};
      function go(){var was=n;paint({runs:[]},"");return n>was;}
      sel="r1/coder";KEY_OK=true;
      threads[sel]={name:"coder",can_send:true,steer:{left:2,max:5},items:[]};
      var ok=go(),a=COMPOSER,h=a._sel._h;
      h.mousedown({});ok=ok&&!go();
      a._sel.value="note";h.change();
      ok=ok&&go()&&a._ta._focused===true;       // picked with the pointer
      // picked with the keys: the focus stays on the dropdown, so the arrows
      // go on from Ask to Note to Steer now -- even after an earlier pointer pick
      a._ta._focused=false;
      var v=["ask","note","steer"];
      for(var j=0;j<v.length;j++){
        h.keydown({key:"ArrowDown",preventDefault:function(){}});
        a._sel.value=v[j];h.change();
        ok=ok&&cMode===v[j]&&a._ta._focused===false&&go();}
      var keys=["Enter"," ","ArrowUp","ArrowDown"];
      for(var i=0;i<keys.length;i++){
        h.keydown({key:keys[i],preventDefault:function(){}});
        ok=ok&&!go();h.blur();ok=ok&&go();}
      h.keydown({key:"Tab",preventDefault:function(){}});ok=ok&&go();
      // Alt+Left/Right is the browser's Back and Forward; Alt+Down, Alt+Up and F4
      // open a closed select on Windows
      ["ArrowLeft","ArrowRight"].forEach(function(k){
        h.keydown({key:k,altKey:true,preventDefault:function(){}});ok=ok&&go();});
      [{key:"ArrowDown",altKey:true},{key:"ArrowUp",altKey:true},{key:"F4"}]
        .forEach(function(e){e.preventDefault=function(){};h.keydown(e);
          ok=ok&&!go();h.blur();ok=ok&&go();});
      h.mousedown({});now+=14999;ok=ok&&!go();now+=1;
      return ok&&go();})()''')


def test_steer_button_contrast():
    """The warning button's dark text reads at 4.5:1 on --warn in every theme."""
    text = page_text()
    ink = re.search(r"\.m-btn\.steer\{background:var\(--warn\);"
                    r"border-color:var\(--warn\);color:(#[0-9a-fA-F]{6})\}", text).group(1)
    warns = re.findall(r"--warn:(#[0-9a-fA-F]{6})", text)
    assert len(warns) == 3                      # light and both dark blocks

    def lum(colour):
        parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = [p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4
                   for p in parts]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    for warn in warns:
        hi, lo = sorted((lum(warn), lum(ink)), reverse=True)
        assert (hi + 0.05) / (lo + 0.05) >= 4.5, warn


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_thread_copy_for_side_and_steer():
    def msg(**kw):
        item = {"key": "k", "id": "i", "t": 1700000000, "who": "you", "text": "x",
                "cut": False, "state": "delivered", "state_t": 1700000001,
                "reason": None}
        item.update(kw)
        return _page_html("msgHtml(%s,'coder')" % json.dumps(item))

    side = msg(kind="reply", who="coder", via="side")
    assert ", side answer</span>" in side
    assert "Side answer: the agent didn't see this" in side
    plain = msg(kind="reply", who="coder", via=None)
    assert ", reply</span>" in plain and "Side answer" not in plain

    waiting = msg(kind="ask", state="queued", reason="side", reply="waiting")
    assert "Answering on the side…" in waiting and 'data-fmt="mss"' in waiting
    assert "waiting for a reply" not in waiting and ">queued<" not in waiting
    assert "the first answer on a long session can take up to 30 s" in waiting
    fresh = _page_html('msgHtml({kind:"ask",id:"i",t:Date.now()/1000,text:"x",'
                       'state:"queued",reason:"side",reply:"waiting"},"coder")')
    assert "Answering on the side…" in fresh and "up to 30 s" not in fresh
    answered = msg(kind="ask", reason="side", reply="answered")
    assert "delivered" not in answered          # the agent never got it

    failed = msg(kind="ask", reason="side_ask_failed: <b>exit 1</b>", reply="waiting")
    assert "The side answer failed, so the agent was asked directly" in failed
    assert "waiting for a reply" in failed and "<b>" not in failed

    steered = msg(kind="note", urgent=True, interrupted=True, tool="Bash")
    assert "Stopped Bash and steered" in steered and "delivered" in steered
    no_tool = msg(kind="note", urgent=True, interrupted=True, tool=None)
    assert "Stopped the agent and steered" in no_tool
    hostile = msg(kind="note", urgent=True, interrupted=True, tool="<img>")
    assert "<img>" not in hostile and "Stopped &lt;img&gt; and steered" in hostile
    stuck = msg(kind="note", urgent=True, interrupted=False, tool="Bash",
                reason="steer_interrupt_failed: <b>nope</b>")
    assert "Couldn't stop it; delivered as a note" in stuck and "<b>" not in stuck
    assert "steered" not in stuck
    unread = msg(kind="note", state="undelivered", reason="not_read_after_interrupt",
                 urgent=True, interrupted=False, tool=None)
    assert "The agent did not read this note" in unread
    assert "not_read_after_interrupt" not in unread and "stopped" not in unread.lower()


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_send_uses_the_two_paths_and_reports_refusals():
    """In flight the button is disabled; a refusal keeps every typed word and
    shows the viewer's own error in m-err; a 200 clears the box, flies the words,
    refetches the thread and gives an ask its pending id and listening chain."""
    assert _page_true(_MINI_DOM + '''
      (function(){
      var calls=[],flew=[],qs=[],pr=[];
      global.setTimeout=function(f,ms){qs.push([ms,f]);return qs.length;};
      postJson=function(p,b){calls.push([p,b]);var o={};
        o.then=function(f,r){o._f=f;o._r=r;return o;};pr.push(o);return o;};
      flyFromMail=function(a,t){flew.push([a,t]);};
      fetchThread=function(){};say=function(){};srSay=function(){};
      sel="r1/coder";KEY_OK=true;
      var a=composerNode("r1/coder","coder");
      a._ta.value="  keep me  ";a._ta._h.input();
      a._h.submit({preventDefault:function(){}});
      var ok=calls.length===1&&a._send.disabled===true;       // in flight
      pr[0]._f({status:409,data:{ok:false,error:"run not running (it ended): r1/coder"}});
      ok=ok&&a._err.textContent==="run not running (it ended): r1/coder"&&
        a._ta.value==="  keep me  "&&a._send.disabled===false;  // draft kept
      a._h.submit({preventDefault:function(){}});
      pr[1]._f({status:200,data:{ok:true,id:"n5",state:"queued",answered:null}});
      ok=ok&&calls[1][1].kind==="ask"&&
        pendingAsk["r1/coder"]==="n5"&&qs.length===1&&qs[0][0]===1000&&
        flew.length===1&&flew[0][0]==="r1/coder"&&flew[0][1]==="  keep me  "&&
        a._ta.value===""&&a._err.textContent==="";
      setComposerMode("note");a._ta.value="a note";a._ta._h.input();
      a._h.submit({preventDefault:function(){}});
      pr[2]._f({status:200,data:{ok:true,id:"n6",state:"queued",answered:null}});
      ok=ok&&pendingAsk["r1/coder"]==="n5";          // only an ask is listened for
      // an empty box still SUBMITS from the keyboard (the disabled button cannot
      // be clicked); the server refuses it
      a._ta._h.keydown({key:"Enter",ctrlKey:true,preventDefault:function(){}});
      ok=ok&&calls.length===4&&calls[3][1].text==="";
      pr[3]._f({status:400,data:{ok:false,error:"note text is empty after strip"}});
      ok=ok&&a._err.textContent==="note text is empty after strip";
      a._ta.value="draft kept";a._ta._h.input();
      a._h.submit({preventDefault:function(){}});
      a._ta._h.keydown({key:"Enter",ctrlKey:true,preventDefault:function(){}});
      // mid-flight the chord is stopped by sendFromComposer's guard
      pr[4]._r(new Error("viewer down"));                  // the viewer died mid-send:
      return ok&&calls.length===5&&                        // unstranded button,
        a._err.textContent==="Could not reach the viewer."&&     // said in the error,
        a._ta.value==="draft kept"&&a._send.disabled===false&&   // draft kept
        COMPOSER===a;})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_pending_ask_chain_polls_stops_and_announces_once():
    """The one-second listen, driven: two starts are still one chain; a waiting
    ask keeps it going and says nothing; answered stops it with one bubble over
    the robot and one line for the screen reader; ended stops it silently; the
    agent no longer being the pick stops it too; a finished ask never restarts."""
    assert _page_true('''
      (function(){
      var qs=[],sayC=[],srC=[],ft=0;
      global.setTimeout=function(f,ms){qs.push([ms,f]);return qs.length;};
      say=function(k,w,t){sayC.push([k,w,t]);};
      srSay=function(m){srC.push(m);};
      fetchThread=function(){ft++;};
      sel="r1/coder";KEY_OK=true;
      threads["r1/coder"]={name:"coder",can_send:true,items:[
        {key:"ask:a9",kind:"ask",id:"a9",reply:"waiting"},
        {key:"reply:a9",kind:"reply",id:"a9",reply_to:"a9",text:"Done."}]};
      pendingAsk["r1/coder"]="a9";
      pollAsk("r1/coder");pollAsk("r1/coder");          // two asks of it: one chain
      if(!(qs.length===1&&qs[0][0]===1000))return false;
      qs.shift()[1]();                                  // still waiting: keeps going
      if(!(sayC.length===0&&qs.length===1&&ft===1))return false;
      threads["r1/coder"].items[0].reply="answered";
      qs.shift()[1]();                                  // the answer is in: stop, once
      if(!(qs.length===0&&ft===2&&sayC.length===1&&sayC[0][0]==="r1/coder"&&
           sayC[0][1]==="coder"&&sayC[0][2]==="Done."&&
           srC.length===1&&srC[0]==="coder replied."&&
           !pendingAsk["r1/coder"]))return false;
      pollAsk("r1/coder");                              // answered: never restarts
      if(qs.length!==0)return false;
      pendingAsk["r1/coder"]="a9";
      threads["r1/coder"].items[0].reply="ended";
      pollAsk("r1/coder");qs.shift()[1]();              // ended: stops, says nothing
      if(!(qs.length===0&&sayC.length===1&&!pendingAsk["r1/coder"]))return false;
      pendingAsk["r3/x"]="a1";sel="r3/x";
      pollAsk("r3/x");qs.shift()[1]();          // no thread back yet: keeps listening
      if(!(qs.length===1&&pendingAsk["r3/x"]))return false;
      sel="someone/else";
      qs.shift()[1]();                          // unpicked now: the chain stops
      if(!(qs.length===0&&pendingAsk["r3/x"]))return false;
      pendingAsk["r2/b"]="a9";
      pollAsk("r2/b");qs.shift()[1]();          // an unpicked start stops too
      return qs.length===0;})()''')


# ------------------------------------- the whole-branch review: the key that
# retries, the box that un-disables, the ask that resumes, the caret back

def _refusing_fetch_js():
    """A fetch whose handlers RUN, serving one canned answer: status st, and a
    json() that hands its body to the ok handler -- or, when the body is None,
    rejects it (a 403 whose bytes will not parse)."""
    return ('function mf(st,body){global.fetch=function(){return {'
            'then:function(A){A({status:st,json:function(){return {'
            'then:function(ok,ba){return body===null?ba(new Error("junk"))'
            ':ok(body);},catch:function(){return this;}};}});return this;},'
            'catch:function(){return this;}};};}')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_key_check_retries_and_origin_403_keeps_key():
    """A 403 is READ before it is believed: a body naming "origin" blames the
    page, not the key, so the key stays -- any other 403 body, and a 403 that
    will not even parse, retire it -- in postJson and in the GET paths alike.
    And the check that asked once at load asks again on a good poll while a
    kept key has not proved itself: no oftener than 15 s, never on a standing
    check, never with no key or with a proven one."""
    mf = _refusing_fetch_js()
    # postJson owns the verdict: origin keeps the key, read-only and a body
    # that will not parse drop it
    assert _page_true('(function(){' + mf +
        'KEY="' + K32 + '";KEY_OK=false;'
        'mf(403,{ok:false,error:"origin"});postJson("/api/auth",{});'
        'if(!(KEY==="' + K32 + '"&&KEY_OK===false))return false;'
        'mf(403,{ok:false,error:"read-only"});postJson("/api/send",{});'
        'if(KEY!==null)return false;'
        'KEY="' + K32 + '";mf(403,null);postJson("/api/auth",{});'
        'if(KEY!==null)return false;'
        'KEY="' + K32 + '";mf(403,"origin");postJson("/api/auth",{});'
        'return KEY===null;})()')      # JSON but no object: no error to read,
                                       # so no origin to blame: it drops
    # checkKey tracks the two flags and retires NOTHING itself: postJson alone
    # decides, and the reject side clears the flag too
    assert _page_true('(function(){var pd=[],ps=[];'
        'postJson=function(p,b){pd.push([p,b]);var o={};'
        'o.then=function(f,r){o._f=f;o._r=r;return o;};ps.push(o);return o;};'
        'Date.now=function(){return 500000;};'
        'KEY="' + K32 + '";KEY_OK=false;keyChecking=false;keyCheckAt=0;'
        'checkKey();'
        'if(!(pd[0][0]==="/api/auth"&&keyChecking===true'
        '&&keyCheckAt===500000))return false;'
        'ps[0]._f({status:403,data:{ok:false,error:"origin"}});'
        'if(!(keyChecking===false&&KEY==="' + K32 + '"&&KEY_OK===false))return false;'
        'checkKey();ps[1]._f({status:200,data:{ok:true}});'
        'if(!(keyChecking===false&&KEY_OK===true))return false;'
        'checkKey();ps[2]._r(new Error("net gone"));'
        'return keyChecking===false;})()')
    # the poll re-asks: past 15 s yes, at or under 15 s no, a standing check
    # no, no key no, a proven key no
    assert _page_true('(function(){var ck=0;checkKey=function(){ck++;};'
        'paint=function(){};fetchThread=function(){};fetchFlights=function(){};'
        'global.fetch=function(){return {then:function(A){'
        'var v=A({status:200,json:function(){return {runs:[],page:""};}});'
        'return {then:function(B){B(v);return this;},catch:function(){return this;}};'
        '},catch:function(){return this;}};};'
        'Date.now=function(){return 100000;};sel=null;'
        'KEY="' + K32 + '";KEY_OK=false;keyChecking=false;keyCheckAt=84000;'
        'render();if(ck!==1)return false;'                      # 16 s: ask again
        'keyCheckAt=86000;render();if(ck!==1)return false;'     # 14 s: not yet
        'keyCheckAt=85000;render();if(ck!==1)return false;'     # exactly 15 s: no
        'keyCheckAt=84000;keyChecking=true;render();if(ck!==1)return false;'
        'keyChecking=false;KEY=null;render();if(ck!==1)return false;'
        'KEY="' + K32 + '";KEY_OK=true;render();return ck===1;})()')
    # the GET paths read the body too: the thread keeps a key the Origin lost
    # (and still repaints), read-only drops it, a non-refusal decides nothing;
    # the feed obeys the same rule, unparseable body included
    assert _page_true('(function(){' + mf +
        'var painted=0;lastData={runs:[]};paint=function(){painted++;};'
        'KEY="' + K32 + '";KEY_OK=true;'
        'mf(403,{ok:false,error:"origin"});fetchThread("r/c");'
        'if(!(KEY==="' + K32 + '"&&KEY_OK===true&&painted===1'
        '&&threadBusy["r/c"]===0))return false;'
        'mf(500,null);fetchThread("r/c");'
        'if(!(KEY==="' + K32 + '"&&painted===1&&threadBusy["r/c"]===0))return false;'
        'mf(403,{ok:false,error:"read-only"});fetchThread("r/c");'
        'if(!(KEY===null&&KEY_OK===false&&threadBusy["r/c"]===0))return false;'
        'KEY="' + K32 + '";KEY_OK=true;newFlights=function(){return[]};'
        'flownSet=function(){return{}};markFlown=function(){};playPlan=function(){};'
        'mf(403,{ok:false,error:"origin"});fetchFlights();'
        'if(KEY!=="' + K32 + '")return false;'
        'mf(403,null);fetchFlights();return KEY===null;})()')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_switching_agent_mid_send_reenables_new_box():
    """cBusy is global, so the box built while a send is in flight starts
    disabled -- and the completion must free that one too, not only the box
    that sent. Driven to all three endings: the 200, a refusal and a viewer
    that never replied. The new box is TYPED into first, so only the landing
    can be what frees its buttons (an empty box is disabled by right)."""
    assert _page_true(_MINI_DOM + '''
      (function(){
      var pr=[];
      postJson=function(p,b){var o={};o.then=function(f,r){o._f=f;o._r=r;return o;};
        pr.push(o);return o;};
      flyFromMail=function(){};fetchThread=function(){};say=function(){};
      srSay=function(){};
      function one(addr,land){
        sel=addr;
        var a=composerNode(addr,"u");
        a._ta.value="words";a._ta._h.input();
        a._h.submit({preventDefault:function(){}});
        if(a._send.disabled!==true)return false;              // in flight
        var b=composerNode(addr+"2","v");                     // away mid-send
        if(b._send.disabled!==true)return false;
        b._ta.value="typing";b._ta._h.input();                // typed: only the
        if(b._send.disabled!==true)return false;              // landing may free it
        land(pr[pr.length-1]);
        return b._send.disabled===false&&cBusy===0;}
      return one("r1/a",function(o){o._f({status:200,data:{ok:true,id:"n1",
          state:"queued",answered:null}});})&&
        one("r2/b",function(o){o._f({status:409,data:{ok:false,error:"no"}});})&&
        one("r3/c",function(o){o._r(new Error("viewer down"));});})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_pending_ask_resumes_on_reselect():
    """The one-second chain gives up for good when the agent is unpicked --
    but the ask stays pending, and picking the agent again takes the listen
    back up: exactly one chain (pollAsk already refuses a second), and a
    second pick does not double it."""
    assert _page_true('''
      (function(){
      var qs=[];
      global.setTimeout=function(f,ms){qs.push([ms,f]);return qs.length;};
      sel="r1/coder";KEY_OK=false;
      pendingAsk["r1/coder"]="a9";
      pollAsk("r1/coder");                                   // listening
      if(!(qs.length===1&&qs[0][0]===1000))return false;
      sel="someone/else";                                    // away
      qs.shift()[1]();                                       // the chain gives up
      if(!(qs.length===0&&pollChain["r1/coder"]===0&&
           pendingAsk["r1/coder"]==="a9"))return false;      // ... the ask stays
      selectAgent("r1/coder",false);                         // back: it listens again
      if(!(qs.length===1&&qs[0][0]===1000&&pollChain["r1/coder"]===1))return false;
      selectAgent("r1/coder",false);                         // a second pick: one chain
      return qs.length===1&&pollChain["r1/coder"]===1;})()''')


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_focus_returns_to_textarea_after_send():
    """A good send rebuilds the buttons -- and with them the keyboard focus.
    The caret was inside the box when the send started, so it goes back to
    the textarea after the rebuild; a box with no caret in it, and one the
    user switched away from before the landing, never grab the focus."""
    assert _page_true(_MINI_DOM + '''
      (function(){
      var pr=[];
      postJson=function(p,b){var o={};o.then=function(f,r){o._f=f;o._r=r;return o;};
        pr.push(o);return o;};
      flyFromMail=function(){};fetchThread=function(){};say=function(){};
      srSay=function(){};
      sel="r1/coder";KEY_OK=true;
      var a=composerNode("r1/coder","coder");
      a._ta.value="hello";a._ta._h.input();
      document.activeElement=a._ta;a._ta._focused=false;     // caret inside
      a._h.submit({preventDefault:function(){}});
      document.activeElement=null;                           // the rebuild drops it
      pr[0]._f({status:200,data:{ok:true,id:"n1",state:"queued",answered:null}});
      if(a._ta._focused!==true)return false;                 // back in the box
      var b=composerNode("r2/beta","beta");
      b._ta.value="hi";b._ta._h.input();
      document.activeElement=null;b._ta._focused=false;      // no caret anywhere
      b._h.submit({preventDefault:function(){}});
      pr[1]._f({status:200,data:{ok:true,id:"n2",state:"queued",answered:null}});
      if(b._ta._focused)return false;                        // the quiet box stays quiet
      var c=composerNode("r3/gamma","gamma");
      c._ta.value="x";c._ta._h.input();
      document.activeElement=c._ta;c._ta._focused=false;     // caret in C ...
      c._h.submit({preventDefault:function(){}});
      var d=composerNode("r4/d","d");                        // ... switched before 200
      pr[2]._f({status:200,data:{ok:true,id:"n3",state:"queued",answered:null}});
      var e=composerNode("r5/eps","eps");
      e._ta.value="y";e._ta._h.input();
      document.activeElement=e._send;                        // caret on a button:
      e._h.submit({preventDefault:function(){}});  // inside too
      pr[3]._f({status:200,data:{ok:true,id:"n4",state:"queued",answered:null}});
      return c._ta._focused===false&&d._ta._focused!==true&&e._ta._focused===true;})()''')
