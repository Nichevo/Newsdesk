"""Shared look for the Desk pages: the frame with the menu, the styles and a small chart kit.

The charts are drawn in the browser as SVG by CHART_JS (no outside libraries, so pages work
offline). Every chart shows its values on hover; bars carry their numbers.
"""

from __future__ import annotations

import html
import json
import secrets

from newsdesk import safe

# The menu: the Desk, then groups that open on hover or focus. Topic pages are added from themes.NAMES.
# An entry with no address ("", "Heading") is a small heading inside the group.
GROUPS = [
    ("News", [("/stories", "Stories"), ("/storylines", "Storylines"), ("/events", "Events and claims"),
              ("/coming", "Coming up"), ("/updates", "War updates (Telegram)"), ("/articles", "Latest articles")]),
    ("Topics", []),
    ("Analysis", [("", "Overview"), ("/week", "Week"), ("/worth", "Worth a look"), ("/interests", "Your interests"),
                  ("", "Who says what"), ("/leaning", "Leaning"), ("/mood", "Good or bad news"), ("/spread", "How news moves"),
                  ("/compare", "Compare terms"),
                  ("", "What's coming and what we missed"), ("/forecasts", "Forecasts"),
                  ("/signs", "Early signs and blind spots"), ("/figures", "Against the figures"), ("/attention", "Attention")]),
    ("Explore", [("/search", "Search"), ("/trending", "Trending searches"), ("/map", "Map"), ("/history", "History (GDELT)"), ("/entities", "Companies and markets"),
                 ("/people", "People, organisations and places")]),
    ("System", [("/sources", "Sources and worker"), ("/pipeline", "Pipeline"), ("/phone", "Phone alerts"), ("/reader-news", "Reader news"), ("/docs", "For other apps"), ("/translations", "Translation check"), ("/stats", "Stats")]),
]
PAGES = [("/", "Desk")] + [p for _, items in GROUPS for p in items if p[0]]   # every page in the menu, flat

# The tab icon: a folded newspaper, white on the header blue. Browsers show a plain globe without one.
ICON_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            '<rect width="64" height="64" rx="14" fill="#1d2bd8"/>'
            '<path d="M14 16h30v30a4 4 0 0 0 4 4H18a4 4 0 0 1-4-4z" fill="#fff"/>'
            '<path d="M44 26h6v20a4 4 0 0 1-8 0V26z" fill="#fff" opacity=".75"/>'
            '<rect x="19" y="21" width="20" height="6" rx="1.5" fill="#1d2bd8"/>'
            '<path d="M19 32h20M19 37h20M19 42h13" stroke="#1d2bd8" stroke-width="3" stroke-linecap="round"/></svg>')

STYLE = """
*{box-sizing:border-box}
body{margin:0;font:15px/1.45 system-ui,sans-serif;color:#121318;background:#fff}
header{background:#1d2bd8;color:#fff;padding:12px 24px;display:flex;gap:28px;align-items:center;flex-wrap:wrap}
header h1{margin:0;font-size:24px}header h1 a{color:#fff;text-decoration:none}
nav.menu{display:flex;gap:4px;flex-wrap:wrap;align-items:center}nav.menu>a,nav.menu .grp>button{color:#fff;opacity:.85;font:600 15px system-ui;
background:none;border:0;padding:6px 9px;text-decoration:none;cursor:pointer;border-radius:6px}
nav.menu>a.on,nav.menu .grp.on>button{opacity:1;box-shadow:inset 0 -2px 0 #fff;border-radius:0}nav.menu .grp{position:relative}
nav.menu .grp>div{display:none;position:absolute;top:100%;left:0;z-index:20;background:#fff;border:1px solid #dcdee6;border-radius:8px;
box-shadow:0 6px 20px rgba(0,0,0,.15);padding:6px;min-width:230px}
nav.menu .grp:hover>div,nav.menu .grp:focus-within>div{display:block}
nav.menu .grp>div a{display:block;color:#121318;padding:6px 10px;border-radius:5px;white-space:nowrap}nav.menu .grp>div a:hover,
nav.menu .grp>div a.on{background:#eef0fb;text-decoration:none}nav.menu .grp>div .hd{display:block;color:#575a66;font:700 11px system-ui;
text-transform:uppercase;letter-spacing:.03em;padding:8px 10px 2px;white-space:nowrap}nav.menu .grp>div .hd:first-child{padding-top:2px}nav.menu .grp>div .n{color:#575a66;font-size:12px;margin-left:6px}
header form.q{margin-left:auto}header form.q input{border:0;width:210px}header .health{color:#fff;font-size:12.5px;opacity:.9}
header .dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:5px;background:#9aa0ad}
header .dot.ok{background:#7ee08f}header .dot.warn{background:#ffc857}header .sub{opacity:.85;font-size:13px;flex-basis:100%;margin-top:-4px}
main{max-width:1240px;margin:0 auto;padding:12px 24px 48px}h2{margin:30px 0 4px;font-size:19px}
h2+p.muted{margin-top:0}
table{border-collapse:collapse;width:100%;font-size:13.5px}td,th{text-align:left;padding:5px 8px;border-bottom:1px solid #dcdee6;vertical-align:top}
th{color:#575a66;font-weight:600}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.muted{color:#575a66;font-size:13px}.tiles{display:flex;gap:12px;flex-wrap:wrap;margin:8px 0}
.tile{border:1px solid #dcdee6;border-radius:8px;padding:10px 14px;min-width:150px}.tile b{display:block;font-size:22px}
.s-ok{color:#1d7a35}.s-quiet,.s-failing{color:#b25e00}.s-refused{color:#c4361d}.s-off,.s-never{color:#8a8d99}
.tag{font-size:11.5px;border:1px solid #dcdee6;border-radius:4px;padding:0 5px;margin-left:4px;color:#575a66;white-space:nowrap}
a.tag.theme{text-decoration:none;border-color:#c9d3e8;color:#3d4f7a;background:#f4f6fb}
.tag.ent{border-color:#b9d8c4;color:#1f5f3a;background:#f2f8f4}.tag.moving{border-color:#d9a400;color:#7a5c00;background:#fff8e0}
.own-state,.own-party{border-color:#c4361d;color:#c4361d}.own-public{border-color:#1d2bd8;color:#1d2bd8}.own-official{border-color:#6b4fa0;color:#6b4fa0}
.own-independent{border-color:#1d7a35;color:#1d7a35}
button,.btn{font:600 13px system-ui;padding:6px 12px;border-radius:6px;border:1px solid #1d2bd8;background:#fff;color:#1d2bd8;cursor:pointer;text-decoration:none;display:inline-block}
.btn.on{background:#1d2bd8;color:#fff}
form.filters{display:flex;gap:8px;align-items:center;margin:6px 0;flex-wrap:wrap}select,input{font:14px system-ui;padding:5px 7px;border:1px solid #c5c8d3;border-radius:6px}
a{color:#1d2bd8;text-decoration:none}a:hover{text-decoration:underline}
details summary{cursor:pointer;color:#1d2bd8;font-weight:600;margin:6px 0}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:24px}.grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}
@media(max-width:900px){.grid2,.grid4{grid-template-columns:1fr}}
.chart{position:relative;width:100%}.chart svg{display:block;width:100%;height:auto;overflow:visible}
.tip{position:absolute;pointer-events:none;background:#fff;border:1px solid #c5c8d3;border-radius:6px;padding:6px 9px;font-size:12.5px;box-shadow:0 2px 6px rgba(0,0,0,.08);white-space:nowrap;z-index:5}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12.5px;color:#575a66;margin:4px 0}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.hbar{display:grid;grid-template-columns:150px 1fr 70px;gap:8px;align-items:center;font-size:13.5px;margin:3px 0}
.hbar .bar{height:16px;background:#1d2bd8;border-radius:3px;min-width:2px}.hbar .v{text-align:right;font-variant-numeric:tabular-nums}
.stage{border:1px solid #dcdee6;border-radius:8px;padding:10px 12px}.stage.off{border-style:dashed;background:#fafafc}
.stage b{font-size:15px}.stage .big{font-size:22px;font-weight:700}
.flow{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}@media(max-width:900px){.flow{grid-template-columns:1fr 1fr}}
.stage .num{display:inline-block;width:20px;height:20px;border-radius:10px;background:#1d2bd8;color:#fff;font-size:12px;text-align:center;line-height:20px;margin-right:6px}
.stage.off .num{background:#9aa0ad}
mark{background:#fde7a6;padding:0 1px}.result{padding:9px 0;border-bottom:1px solid #eceef3}.result .h{font-weight:600}
.cols{display:grid;grid-template-columns:240px 1fr;gap:24px}@media(max-width:900px){.cols{grid-template-columns:1fr}}
.facet h3{font-size:13px;color:#575a66;margin:14px 0 4px;text-transform:uppercase;letter-spacing:.03em}
.mapwrap{display:grid;grid-template-columns:minmax(0,1fr) 330px;gap:18px;align-items:start}
@media(max-width:1000px){.mapwrap{grid-template-columns:1fr}}
#worldmap svg{width:100%;height:auto;background:#dce6f2;border-radius:6px}
#worldmap path{stroke:#9aa3b5;stroke-width:.3;cursor:pointer}#worldmap path:hover{stroke:#111;stroke-width:.6}
#worldmap path.sel{stroke:#111;stroke-width:.9}
.legend{display:flex;gap:10px;flex-wrap:wrap;align-items:center;font-size:12.5px;margin:6px 0}
.legend i{display:inline-block;width:14px;height:10px;margin-right:4px;vertical-align:middle}
.cpanel h2{margin:0 0 4px}.cpanel .bar{display:flex;align-items:center;gap:6px;font-size:13px;margin:2px 0}
.cpanel .bar b{display:inline-block;height:9px;background:#1d2bd8;border-radius:2px}
.result .en{color:#3c3f4a;font-size:13.5px;margin:1px 0 2px}
:root{--c0:#1d2bd8;--c1:#e8730c;--c2:#1d7a35;--c3:#c4361d;--c4:#7a3fc4;--c5:#0a8f8f}
.saved{display:flex;align-items:center;gap:4px}.saved a{flex:1}.saved form{margin:0}
.saved .x{border:0;background:none;color:#9aa0ad;cursor:pointer;font-size:15px;padding:0 3px}.saved .x:hover{color:#c4361d}
.facet a{display:flex;justify-content:space-between;font-size:13.5px;padding:1px 0}
.note{background:#f4f5f9;border-radius:6px;padding:8px 12px;font-size:13.5px;color:#3c3f4a}
.sc{display:inline-block;min-width:34px;text-align:center;font:700 12.5px system-ui;border-radius:4px;padding:1px 5px;color:#fff;background:#9aa0ad}
.sc.s3{background:#7a1010}.sc.s2{background:#c4361d}.sc.s1{background:#e8730c}.sc.s0{background:#b9bcc7}
.ln{font-size:12.5px;font-weight:600;white-space:nowrap}.ln.left{color:#1d2bd8}.ln.right{color:#c4361d}.ln.centre{color:#575a66}
.ln.against{color:#7a3fc4}.ln.official{color:#0a6b6b}.ln.middle{color:#575a66}.ln.outlet{font-weight:400;font-style:italic;opacity:.8}
.deskhead{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin:22px 0 10px}.deskhead h1,.deskhead h2{margin:0;font-size:22px}
.deskhead h2{font-size:19px}.deskhead>a{margin-left:auto;font-weight:600}
.cards5,.cards4,.cards3{display:grid;gap:12px}.cards5{grid-template-columns:repeat(5,minmax(0,1fr))}
.cards4{grid-template-columns:repeat(4,minmax(0,1fr))}.cards3{grid-template-columns:repeat(3,minmax(0,1fr));margin-top:16px;align-items:start}
@media(max-width:1000px){.cards5,.cards4{grid-template-columns:repeat(2,minmax(0,1fr))}.cards3{grid-template-columns:1fr!important}}
.card{background:#fff;border:1px solid #dcdee6;border-radius:10px;padding:12px 14px;color:#121318;display:flex;flex-direction:column;gap:6px}
a.card:hover{text-decoration:none;border-color:#9aa3e8;box-shadow:0 2px 8px rgba(29,43,216,.08)}.card h3{margin:0;font-size:15.5px}
.card .top{display:flex;justify-content:space-between;align-items:baseline;gap:8px;font-size:12.5px;color:#575a66}
.card .top b{color:#121318;font-size:14.5px}.card .score,.srow .score{color:#1d2bd8;font-size:16px}.card .t{font-size:14.5px;line-height:1.3}
.card.story .sides{width:100%}
.cards2{display:grid;gap:12px;grid-template-columns:repeat(2,minmax(0,1fr))}@media(max-width:900px){.cards2{grid-template-columns:1fr}}
.card.story2{display:flex;flex-direction:row;gap:16px;align-items:flex-start;color:inherit;text-decoration:none}
.card.story2 .ph{width:150px;height:112px;object-fit:cover;border-radius:6px;flex:none;background:#eceef3}
.card.story2.lead{grid-column:1/-1}.card.story2.lead .ph{width:320px;height:214px}.card.story2.lead .t{font-size:22px;line-height:1.25}
@media(max-width:700px){.card.story2{flex-direction:column}.card.story2 .ph,.card.story2.lead .ph{width:100%;height:180px}}
.card.story2 .body{display:flex;flex-direction:column;gap:7px;min-width:0;flex:1}
.card.story2 .top{display:flex;gap:10px;align-items:baseline;color:#575a66;font-size:13px}.card.story2 .score{font-size:18px;color:#111}
.card.story2 .t{font-size:16.5px;line-height:1.3;color:#111}.card.story2 .axes{display:flex;flex-direction:column;gap:6px}
.card.story2 .ax{display:grid;grid-template-columns:110px minmax(80px,1fr) auto;gap:3px 10px;align-items:center;font-size:12.5px}
.card.story2 .ax .al{color:#575a66;font-weight:600}.card.story2 .ax .sides{height:12px;width:100%}
.card.story2 .ax .av{text-align:right}.card.story2 .ax .bw{grid-column:2/4;font-size:12px}
.card.story2.lead .ax{grid-template-columns:130px minmax(160px,1fr) auto auto}.card.story2.lead .ax .bw{grid-column:3;grid-row:1}
.card.story2.lead .ax .av{grid-column:4}.card.story2 .facts{font-size:12.5px;color:#33363f}.card.story2 .small{font-size:12px}.card.topic .num{display:flex;align-items:flex-end;gap:8px}.card.topic .num>b{font-size:24px;line-height:1}
.card.topic .num .spark{margin-left:auto;flex:none}.card.topic .num .lbl{white-space:nowrap;font-size:12px}.card.topic .h{font-size:12.5px;line-height:1.3}.card.topic.more{background:#eef0fb;border-style:dashed;
align-items:center;justify-content:center;color:#1d2bd8;font-weight:600}.card .head{display:flex;justify-content:space-between;align-items:baseline}
.card .head a{font-size:12.5px;font-weight:600}.panel p.muted{margin:0 0 2px;font-size:12px}
.panel .row{display:flex;gap:8px;padding:5px 0;border-top:1px solid #eceef3;font-size:13px}.panel .row>:first-child{flex:1}
.panel .row b{white-space:nowrap;font-weight:600}.card.balance{flex-direction:row;flex-wrap:wrap;gap:10px 26px;align-items:center;margin-top:16px}
.card.balance a{margin-left:auto;font-weight:600}.srow{display:grid;grid-template-columns:40px minmax(0,1fr) 100px;gap:10px;padding:8px 0;
border-top:1px solid #eceef3;align-items:center}.srow .sides{width:100%}.tile b{display:block}
.sides{display:inline-flex;height:10px;width:90px;border-radius:2px;overflow:hidden;background:#eceef3;vertical-align:middle}
.sides i{display:block;height:100%}
.sidecols{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}.sidecols div{font-size:13.5px}
.sidecols h3{font-size:13px;margin:6px 0 2px}
.rrow{display:grid;grid-template-columns:1fr 1fr;gap:22px;border-bottom:1px solid #eceef3}.rrow p{margin:8px 0;line-height:1.55}
.rrow .orig{color:#3c3f4a}#paras>p{max-width:760px;line-height:1.6}.lead p{font-weight:600}
@media(max-width:900px){.rrow{grid-template-columns:1fr;gap:0}}
a.rd{font-size:12px;font-weight:600;margin-left:6px}
.copymd{font-size:12px;padding:3px 9px;font-weight:600;vertical-align:middle;margin-left:8px;border-color:#c5c8d3;color:#3c3f4a}
.foot{max-width:1240px;margin:0 auto;padding:10px 24px 26px;border-top:1px solid #eceef3;color:#575a66;font-size:12.5px;display:flex;gap:6px 14px;align-items:center;flex-wrap:wrap}
.foot form{margin:0}.foot button,button.plain{border:0;background:none;padding:0;color:#1d2bd8;font:inherit;cursor:pointer}
kbd{font:600 12px ui-monospace,Consolas,monospace;border:1px solid #c5c8d3;border-bottom-width:2px;border-radius:4px;padding:1px 6px;background:#fafafc;color:#121318}
dialog.keys{border:1px solid #c5c8d3;border-radius:10px;padding:16px 22px;min-width:330px;box-shadow:0 10px 40px rgba(0,0,0,.2)}dialog.keys h2{margin:0 0 8px}
dialog.keys td:first-child{white-space:nowrap;width:80px}main a.at{outline:2px solid #1d2bd8;outline-offset:3px;border-radius:3px}
pre{background:#f4f5f9;border-radius:6px;padding:10px 14px;overflow:auto;font:13px/1.5 ui-monospace,Consolas,monospace}
"""

# The button on the Desk, Week, story and storyline pages; PAGE_JS makes it work.
COPY = '<button type="button" class="copymd" title="Copy this page as Markdown, for notes, an email or an AI chat">Copy as Markdown</button>'

PAGE_JS = r"""
document.querySelectorAll('[data-submit]').forEach(x=>x.addEventListener('change',()=>x.form.submit()));
document.querySelectorAll('[data-ask]').forEach(x=>x.addEventListener('click',ev=>{if(!confirm(x.dataset.ask))ev.preventDefault();}));
document.querySelectorAll('.copymd').forEach(b=>b.addEventListener('click',async()=>{
  const u=new URL(location.href);u.searchParams.set('format','md');u.hash='';const was=b.textContent;b.textContent='Copying\u2026';
  const text=fetch(u).then(r=>{if(!r.ok)throw new Error(r.status);return r.text();});
  try{
    if(window.ClipboardItem&&navigator.clipboard.write)await navigator.clipboard.write([new ClipboardItem({'text/plain':text.then(t=>new Blob([t],{type:'text/plain'}))})]);
    else await navigator.clipboard.writeText(await text);
    b.textContent='Copied';setTimeout(()=>b.textContent=was,2000);
  }catch(err){const a=document.createElement('a');a.href=u;a.textContent='The browser did not allow copying: open it as text';a.className='rd';b.replaceWith(a);}
}));
"""

KEYS = [("/", "Search"), ("g d", "Desk"), ("g w", "Week"), ("g s", "Stories"), ("g l", "Storylines"), ("g c", "Coming up"), ("g t", "Trending searches"),
        ("j", "Next story on the page"), ("k", "Previous story"), ("Enter", "Open it"), ("w", "Watch or stop watching (on a storyline, or a story in one)"),
        ("c", "Copy the page as Markdown"), ("?", "This list")]
KEYS_JS = r"""
(()=>{const GO={d:'/',w:'/week',s:'/stories',l:'/storylines',c:'/coming',t:'/trending'};let g=0,at=-1;
const dlg=document.querySelector('dialog.keys');const show=()=>dlg.open?dlg.close():dlg.showModal();
document.getElementById('showkeys').addEventListener('click',show);dlg.addEventListener('click',ev=>{if(ev.target===dlg)dlg.close();});
const links=()=>{const out=[];document.querySelectorAll('main a[href^="/story/"]').forEach(a=>{if(a.offsetParent&&!out.some(b=>b.getAttribute('href')===a.getAttribute('href')))out.push(a);});return out;};
function move(d){const L=links();if(!L.length)return;const cur=document.querySelector('main a.at');at=cur?L.indexOf(cur):-1;at=Math.min(L.length-1,Math.max(0,at+d));
  if(cur)cur.classList.remove('at');const a=L[at];a.classList.add('at');a.focus({preventScroll:true});a.scrollIntoView({block:'center'});}
document.addEventListener('keydown',ev=>{
  if(ev.ctrlKey||ev.metaKey||ev.altKey||ev.isComposing)return;const t=ev.target;
  if(t.closest&&t.closest('input,textarea,select,[contenteditable]')){if(ev.key==='Escape')t.blur();return;}
  if(dlg.open&&ev.key!=='?')return;
  const was=g&&Date.now()-g<1500;g=0;const k=ev.key;
  if(was&&GO[k]){ev.preventDefault();location.href=GO[k];return;}
  if(k==='g'){g=Date.now();return;}
  if(k==='/'){ev.preventDefault();document.querySelector('header input[name=q]').focus();}
  else if(k==='?'){ev.preventDefault();show();}
  else if(k==='j')move(1);else if(k==='k')move(-1);
  else if(k==='w'){const b=document.querySelector('form[action$="/watch"] button');if(b)b.click();}
  else if(k==='c'){const b=document.querySelector('.copymd');if(b)b.click();}
});})();
"""

CHART_JS = r"""
const PAL=['#1d2bd8','#e8730c','#1d7a35','#c4361d','#7a3fc4','#0a8f8f','#b3197a','#6b6e7a','#c99a06','#3f7ad6','#8a5a2b','#2fa36b','#d4436f','#5c5fd6','#9aa0ad','#333'];
const LEANC={left:'#1d2bd8',centre:'#9aa0ad',right:'#c4361d',unrated:'#e3e5ec'};
const ESTC={against:'#7a3fc4',middle:'#9aa0ad',official:'#0a6b6b',unrated:'#e3e5ec'};
const OWNC={independent:'#1d7a35',public:'#1d2bd8',state:'#c4361d',party:'#7a1010',official:'#6b4fa0',unknown:'#9aa0ad'};
const fmt=v=>v==null?'–':(Math.abs(v)>=1000?Math.round(v).toLocaleString():(Math.round(v*10)/10).toLocaleString());
function safeText(t){return String(t==null?'':t).replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');}   // text from outside, for innerHTML
function el(tag,attrs,text){const e=document.createElementNS('http://www.w3.org/2000/svg',tag);for(const k in attrs)e.setAttribute(k,attrs[k]);if(text!=null)e.textContent=text;return e;}
function niceMax(v){if(v<=0)return 1;const p=Math.pow(10,Math.floor(Math.log10(v)));for(const m of[1,2,2.5,5,10])if(m*p>=v)return m*p;return 10*p;}
function legend(host,series){const d=document.createElement('div');d.className='legend';series.forEach(s=>{const i=document.createElement('span');const b=document.createElement('i');b.style.background=s.color;i.appendChild(b);i.appendChild(document.createTextNode(s.name));d.appendChild(i);});host.appendChild(d);}
// x: labels; series: [{name, values, color}]; opts: {bars, stacked, height, unit, note}
function chart(host,x,series,opts={}){
  if(typeof host==='string')host=document.getElementById(host);host.innerHTML='';
  if(!x.length){host.innerHTML='<p class="muted">Nothing yet: this fills in as Newsdesk runs.</p>';return;}
  series.forEach((s,i)=>s.color=s.color||PAL[i%PAL.length]);
  if(series.length>1&&!opts.noLegend)legend(host,series);
  const W=Math.max(320,Math.round(host.clientWidth||760)),H=opts.height||220,L=48,R=12,T=10,B=26,iw=W-L-R,ih=H-T-B;
  let max=0;x.forEach((_,i)=>{if(opts.stacked){let t=0;series.forEach(s=>t+=(s.values[i]||0));max=Math.max(max,t);}else series.forEach(s=>max=Math.max(max,s.values[i]||0));});
  let min=0;if(!opts.stacked&&!opts.bars)series.forEach(s=>s.values.forEach(v=>{if(v!=null&&v<min)min=v;}));
  if(min<0){const m=niceMax(Math.max(-min,max));min=-m;max=max>0?m:0;}else max=niceMax(max);const span=(max-min)||1;const wrap=document.createElement('div');wrap.className='chart';host.appendChild(wrap);
  const svg=el('svg',{viewBox:`0 0 ${W} ${H}`});wrap.appendChild(svg);
  for(let k=0;k<=4;k++){const y=T+ih-ih*k/4;svg.appendChild(el('line',{x1:L,x2:W-R,y1:y,y2:y,stroke:'#e6e8ee'}));svg.appendChild(el('text',{x:L-6,y:y+4,'text-anchor':'end','font-size':11,fill:'#575a66'},fmt(min+span*k/4)));}
  const n=x.length,bw=iw/n,X=i=>L+bw*i+bw/2,Y=v=>T+ih-ih*((v-min)/span);
  const every=Math.max(1,Math.ceil(n/Math.max(3,Math.floor(W/80))));
  x.forEach((lab,i)=>{if(i%every===0||i===n-1)svg.appendChild(el('text',{x:X(i),y:H-8,'text-anchor':'middle','font-size':11,fill:'#575a66'},opts.xfmt?opts.xfmt(lab):lab));});
  if(opts.bars){x.forEach((_,i)=>{let base=0;series.forEach((s,j)=>{const v=s.values[i]||0;if(!v)return;const w=opts.stacked?bw*0.75:bw*0.75/series.length;const x0=opts.stacked?X(i)-w/2:X(i)-bw*0.375+w*j;const y0=opts.stacked?Y(base+v):Y(v);const h=opts.stacked?Y(base)-Y(base+v):Y(0)-Y(v);svg.appendChild(el('rect',{x:x0,y:y0,width:Math.max(w,1),height:Math.max(h,0.5),fill:s.color}));if(opts.stacked)base+=v;});});}
  else{series.forEach(s=>{let d='';s.values.forEach((v,i)=>{if(v==null)return;d+=(d?'L':'M')+X(i).toFixed(1)+' '+Y(v).toFixed(1);});svg.appendChild(el('path',{d,fill:'none',stroke:s.color,'stroke-width':s.width||2,'stroke-dasharray':s.dash||''}));if(n<=40)s.values.forEach((v,i)=>{if(v!=null)svg.appendChild(el('circle',{cx:X(i),cy:Y(v),r:2.5,fill:s.color}));});});}
  if(opts.mark!=null){const i=x.indexOf(opts.mark);if(i>=0){svg.appendChild(el('line',{x1:X(i),x2:X(i),y1:T,y2:T+ih,stroke:'#c99a06','stroke-dasharray':'4 3'}));svg.appendChild(el('text',{x:X(i)+4,y:T+11,'font-size':11,fill:'#8a6a00'},opts.markLabel||''));}}
  const tip=document.createElement('div');tip.className='tip';tip.style.display='none';wrap.appendChild(tip);
  const hl=el('line',{y1:T,y2:T+ih,stroke:'#9aa0ad',visibility:'hidden'});svg.appendChild(hl);
  svg.addEventListener('mousemove',ev=>{const r=svg.getBoundingClientRect();const px=(ev.clientX-r.left)*W/r.width;const i=Math.min(n-1,Math.max(0,Math.floor((px-L)/bw)));
    hl.setAttribute('x1',X(i));hl.setAttribute('x2',X(i));hl.setAttribute('visibility','visible');
    let rows=series.filter(s=>s.values[i]!=null&&(s.values[i]||!opts.stacked)).map(s=>`<div><i style="display:inline-block;width:9px;height:9px;background:${s.color};margin-right:5px"></i>${safeText(s.name)}: <b>${fmt(s.values[i])}</b>${opts.unit||''}</div>`);
    if(opts.stacked){let t=0;series.forEach(s=>t+=(s.values[i]||0));rows.push(`<div>Total: <b>${fmt(t)}</b></div>`);}
    tip.innerHTML=`<div><b>${safeText(opts.xfmt?opts.xfmt(x[i]):x[i])}</b></div>`+rows.slice(0,18).join('');tip.style.display='block';
    const left=(X(i)/W)*r.width;tip.style.left=(left>r.width*0.6?left-tip.offsetWidth-10:left+10)+'px';tip.style.top='8px';});
  svg.addEventListener('mouseleave',()=>{tip.style.display='none';hl.setAttribute('visibility','hidden');});
  if(opts.note){const p=document.createElement('p');p.className='muted';p.textContent=opts.note;host.appendChild(p);}
}
// rows: [{label, value, sub, href, color}]
function hbars(host,rows,opts={}){if(typeof host==='string')host=document.getElementById(host);host.innerHTML='';
  if(!rows.length){host.innerHTML='<p class="muted">Nothing yet.</p>';return;}const max=Math.max(...rows.map(r=>r.value))||1;
  rows.forEach(r=>{const d=document.createElement('div');d.className='hbar';const a=document.createElement(r.href?'a':'span');if(r.href)a.href=r.href;a.textContent=r.label;
    const bw=document.createElement('div');const b=document.createElement('div');b.className='bar';b.style.width=(100*r.value/max)+'%';if(r.color)b.style.background=r.color;bw.appendChild(b);
    if(r.sub){const s=document.createElement('div');s.className='muted';s.style.fontSize='11.5px';s.textContent=r.sub;bw.appendChild(s);}
    const v=document.createElement('span');v.className='v';v.textContent=fmt(r.value);d.append(a,bw,v);host.appendChild(d);});}
function spark(values,color){const W=120,H=24,max=Math.max(1,...values);const pts=values.map((v,i)=>`${(i*(W-2)/Math.max(1,values.length-1)+1).toFixed(1)},${(H-2-(H-4)*v/max).toFixed(1)}`).join(' ');
  return `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}"><polyline points="${pts}" fill="none" stroke="${color||'#1d2bd8'}" stroke-width="1.5"/></svg>`;}
function series(days,obj){return days.map(d=>obj&&obj[d]!=null?obj[d]:0);}
"""


# only scripts carrying this answer's own random word run, so text from outside never does; pictures may come from outlets
POLICY = ("default-src 'none'; script-src 'nonce-{once}'; style-src 'unsafe-inline'; img-src 'self' data: http: https:; connect-src 'self'; "
          "form-action 'self'; base-uri 'none'; object-src 'none'")


def href(url) -> str:
    """A link from outside, ready for an attribute: '#' unless it is an ordinary web address."""
    return html.escape(safe.web_url(url) or "#")


def page(title: str, active: str, body: str, data: dict | None = None, script: str = "", sub: str = "") -> str:
    e = html.escape
    nav = menu(active)
    keys = keys_on()
    once = secrets.token_urlsafe(16)
    foot = footer(keys)
    packed = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c") if data is not None else ""
    data_js = f"const DATA={packed};" if data is not None else ""
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{POLICY.format(once=once)}">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)} - Newsdesk</title><link rel="icon" href="/favicon.svg" type="image/svg+xml"><style>{STYLE}</style></head><body>
<header><h1><a href="/">Newsdesk</a></h1>{nav}
<form class="q" method="get" action="/search"><input name="q" placeholder="Search words, names, outlets" aria-label="Search"></form>
{health()}{f'<span class="sub">{e(sub)}</span>' if sub else ""}</header><main>{body}</main>{foot}
<script nonce="{once}">{CHART_JS}{data_js}{script}</script><script nonce="{once}">{PAGE_JS}{KEYS_JS if keys else ""}</script></body></html>"""


def keys_on() -> bool:
    from newsdesk import config
    return bool(config.load_settings().get("keys_on", True))


def footer(keys: bool) -> str:
    """The foot of every page: the keyboard keys, and the switch for them."""
    e = html.escape
    turn = (f'<form method="post" action="/switch"><input type="hidden" name="key" value="keys_on"><input type="hidden" name="on" value="{0 if keys else 1}">'
            f'<button>{"switch off" if keys else "switch on"}</button></form>')
    if not keys:
        return f'<footer class="foot"><span>Keyboard keys are off</span>{turn}</footer>'
    rows = "".join(f'<tr><td>{" ".join(f"<kbd>{e(k)}</kbd>" for k in ks.split())}</td><td>{e(what)}</td></tr>' for ks, what in KEYS)
    return (f'<footer class="foot"><span>Keyboard: <kbd>/</kbd> search, <kbd>j</kbd> <kbd>k</kbd> next and previous story,</span>'
            f'<button type="button" id="showkeys"><kbd>?</kbd> all keys</button>{turn}</footer>'
            f'<dialog class="keys"><h2>Keyboard keys</h2><table>{rows}</table><form method="dialog" style="margin-top:12px"><button>Close</button></form></dialog>')


def topic_items() -> list[tuple[str, str]]:
    from newsdesk import themes
    return [(f"/topic/{k}", name) for k, name in themes.NAMES.items()]


def menu(active: str) -> str:
    e = html.escape
    out = [f'<a href="/" class="{"on" if active == "/" else ""}">Desk</a>']
    for name, items in GROUPS:
        items = items or topic_items()
        on = any(href and (active == href or (href != "/" and active.startswith(href + "/"))) for href, _ in items)
        links = "".join(f'<a href="{href}" class="{"on" if href == active else ""}">{e(label)}</a>' if href
                        else f'<span class="hd">{e(label)}</span>' for href, label in items)
        out.append(f'<div class="grp{" on" if on else ""}"><button type="button" aria-haspopup="true">{e(name)} &#9662;</button>'
                   f'<div>{links}</div></div>')
    return '<nav class="menu">' + "".join(out) + "</nav>"


def health() -> str:
    """The worker's state in the header, from its heartbeat file (cheap: no database)."""
    from newsdesk import config
    from datetime import datetime, timezone
    try:
        hb = json.loads(config.path("state", "heartbeat.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        hb = {}
    state, at = hb.get("state") or "not running", hb.get("at")
    age = None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(at)).total_seconds() / 60 if at else None
    except ValueError:
        pass
    if state == "paused":
        dot, word = "warn", "Worker paused"
    elif age is not None and age <= 15:
        dot, word = "ok", "Worker running"
    else:
        dot, word = "", "Worker not running"
    return f'<a class="health" href="/sources"><span class="dot {dot}"></span>{html.escape(word)}</a>'


def range_picker(path: str, days: int, extra: str = "", anchor: str = "") -> str:
    opts = [(1, "Day"), (7, "Week"), (30, "30 days"), (90, "90 days"), (365, "Year")]
    tail = f"#{anchor}" if anchor else ""
    return '<div class="filters" style="display:flex;gap:6px;margin:10px 0">' + "".join(
        f'<a class="btn{" on" if d == days else ""}" href="{path}?days={d}{extra}{tail}">{label}</a>' for d, label in opts) + "</div>"


LEAN_COLOURS = {"left": "#1d2bd8", "centre": "#9aa0ad", "right": "#c4361d", "unrated": "#e3e5ec"}
EST_COLOURS = {"against": "#7a3fc4", "middle": "#9aa0ad", "official": "#0a6b6b", "unrated": "#e3e5ec"}


def score_badge(score, story_id=None) -> str:
    """Importance score 0-100 of the story an article is in."""
    if score is None:
        return '<span class="muted" title="Not in a scored story yet">–</span>'
    band = 3 if score >= 60 else 2 if score >= 40 else 1 if score >= 20 else 0
    b = f'<span class="sc s{band}" title="Importance of its story, 0-100">{score:.0f}</span>'
    return f'<a href="/story/{int(story_id)}">{b}</a>' if story_id else b


def lean_badge(v, source: str | None = None, why: str = "") -> str:
    if v is None:
        return '<span class="muted">–</span>'
    side = "left" if v <= -0.75 else "right" if v >= 0.75 else "centre"
    word = {"left": "left", "right": "right", "centre": "centre"}[side]
    tip = ("Outlet's average (this article not measured yet)" if source == "outlet" else "This article") + \
        (": " + why if why else "")
    return (f'<span class="ln {side}{" outlet" if source == "outlet" else ""}" title="{html.escape(tip)}">'
            f'{word} {v:+.1f}</span>')


def tone_badge(v, why: str = "") -> str:
    """Good or bad news (the model's -3..+3 for the article)."""
    if v is None:
        return '<span class="muted">–</span>'
    word, col = (("good news", "#1a7f37") if v >= 1 else ("bad news", "#b42318") if v <= -1 else ("neutral", "#575a66"))
    tip = "How good or bad the news itself is, -3 to +3 (this article)" + (": " + why if why else "")
    return f'<span class="tag" style="color:{col}" title="{html.escape(tip)}">{word} {v:+.0f}</span>'


PIECE_WORDS = {"analysis": "analysis", "opinion": "opinion", "interview": "interview", "explainer": "explainer",
               "live": "live blog", "press_release": "press release", "other": "other kind"}


def code_tags(d: dict) -> str:
    """Kind of piece (when not a plain report), claimed / unverified, sensational headline, home or foreign news."""
    out = []
    if d.get("piece") in PIECE_WORDS:
        out.append(f'<span class="tag" title="Kind of piece (model)">{PIECE_WORDS[d["piece"]]}</span>')
    if d.get("certainty") in ("claimed", "unverified"):
        tip = ("Rests on what one side says" if d["certainty"] == "claimed" else "Rumour or unverified material")
        out.append(f'<span class="tag" style="color:#b7791f" title="{tip} (model)">{d["certainty"]}</span>')
    if (d.get("sensational") or 0) >= 2:
        out.append(f'<span class="tag" style="color:#b42318" title="The headline oversells the story ({d["sensational"]}/3, model)">'
                   f'sensational headline</span>')
    if d.get("home") is not None:
        out.append(f'<span class="tag" title="Whether the outlet\'s own country is in the article">'
                   f'{"home news" if d["home"] else "foreign news"}</span>')
    return " ".join(out)


def est_badge(v, source: str | None = None, why: str = "") -> str:
    if v is None:
        return '<span class="muted">–</span>'
    side = "against" if v <= -0.75 else "official" if v >= 0.75 else "middle"
    word = {"against": "non-estab.", "official": "establishment", "middle": "middle"}[side]
    tip = ("Outlet's average (this article not measured yet)" if source == "outlet" else "This article") + \
        (": " + why if why else "")
    return (f'<span class="ln {side}{" outlet" if source == "outlet" else ""}" title="{html.escape(tip)}">'
            f'{word} {v:+.1f}</span>')


def sides_bar(counts: dict | None, colours: dict, label: str) -> str:
    """A small bar of outlets by side, e.g. left / centre / right, with the numbers on hover."""
    counts = counts or {}
    total = sum(counts.values())
    if not total:
        return '<span class="muted">–</span>'
    tip = f"{label}: " + ", ".join(f"{k} {v}" for k, v in counts.items() if v)
    return f'<span class="sides" title="{html.escape(tip)}">' + "".join(
        f'<i style="width:{100 * counts.get(k, 0) / total:.1f}%;background:{c}"></i>' for k, c in colours.items()
        if counts.get(k)) + "</span>"
