/* CLEVER V3 · page transitions between real pages, header, cursor, intro, boot */
// ---------- transition: cover with the two curtains, then navigate; the next page starts covered (class "arr") and uncovers
function leave(url){if(!A){location.href=url;return}try{sessionStorage.setItem('cs-w','1')}catch(e){}
gsap.timeline({onComplete:()=>{location.href=url}}).set('#wipe',{display:'block'}).fromTo('.wa',{yPercent:100},{yPercent:0,duration:.45,ease:'expo.inOut'}).fromTo('.wb',{yPercent:100},{yPercent:0,duration:.45,ease:'expo.inOut'},.08)}
document.addEventListener('click',e=>{const a=e.target.closest('a[href]');if(!a||e.defaultPrevented||e.button||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||a.target||a.hasAttribute('download'))return;
const u=new URL(a.href,location.href);if(u.origin!==location.origin||!/^https?:$/.test(u.protocol)||/^\/(admin|api|static)/.test(u.pathname))return;
if(u.pathname===location.pathname&&u.search===location.search&&u.hash)return;e.preventDefault();closePanel();leave(u.href)});
function arrive(){if(!ROOT.classList.contains('arr'))return;gsap.timeline({onComplete:()=>{gsap.set('#wipe',{display:'none'});ROOT.classList.remove('arr')}}).set('#wipe',{display:'block'}).fromTo('.wa',{yPercent:0},{yPercent:-100,duration:.7,ease:'expo.inOut'},.05).fromTo('.wb',{yPercent:0},{yPercent:-100,duration:.7,ease:'expo.inOut'},.13)}
// the browser "Back" button restores the page as it was left, i.e. covered
addEventListener('pageshow',e=>{if(e.persisted){ROOT.classList.remove('arr');if(HAS)gsap.set('#wipe',{display:'none'});try{sessionStorage.removeItem('cs-w')}catch(x){}Cart.load();Cart.paint();Wish.paint()}});
// ---------- header, cursor, footer
const hh0=()=>ROOT.style.setProperty('--hh',$('#hd').offsetHeight+'px');hh0();addEventListener('resize',hh0);
if(A){let hh=false;ScrollTrigger.create({start:0,end:'max',onUpdate:s=>{const hide=s.direction===1&&s.scroll()>240&&!mo&&$('#sp').hidden;if(hide!==hh){hh=hide;ROOT.style.setProperty('--hh',hide?'0px':$('#hd').offsetHeight+'px');gsap.to('#hd',{yPercent:hide?-110:0,duration:.45,ease:'power3.out',overwrite:true})}}});
gsap.to('#fw',{yPercent:-14,ease:'none',scrollTrigger:{trigger:'#ft',start:'top bottom',end:'bottom bottom',scrub:true}});
if(FINE){$('#cur').style.opacity=0;addEventListener('pointermove',()=>{$('#cur').style.opacity=1},{once:true});const cx=gsap.quickTo('#cur','x',{duration:.25,ease:'power3'}),cy=gsap.quickTo('#cur','y',{duration:.25,ease:'power3'});addEventListener('pointermove',e=>{cx(e.clientX);cy(e.clientY)});
document.addEventListener('pointerover',e=>{const t=e.target,c=t.closest('.card .pl,.fl'),a=t.closest('a,button,summary,label,input,select,textarea');const cu=$('#cur');cu.classList.toggle('v',!!c&&!t.closest('button'));cu.classList.toggle('h',!c&&!!a);$('#curl').textContent=c?'Дивитись':''})}}
else if(HAS)ScrollTrigger.refresh();
// ---------- intro (once per visit, home page)
function intro(){if(!A||!ROOT.classList.contains('intro')){return false}
window._intro=true;const il=$('#il'),s=split(il,true);gsap.set(s,{yPercent:115});ROOT.classList.add('introgo');lenis&&lenis.stop();const o={v:0};
const tl=gsap.timeline({onComplete:()=>{ROOT.classList.remove('intro','introgo');lenis&&lenis.start();window._intro=false;try{sessionStorage.setItem('cs-intro','1')}catch(e){}}});
$('#intro').onclick=()=>tl.progress(1,false);tl.to(s,{yPercent:0,duration:1,stagger:.08,ease:'power4.out'}).to('#intro .ln i',{scaleX:1,duration:1.4,ease:'power2.inOut'},.2).to(o,{v:100,duration:1.4,ease:'power2.inOut',onUpdate:()=>$('#ic').textContent=Math.round(o.v)},.2)
.to(s,{color:'#39B526',duration:.3,stagger:.04},1.5).to(s,{yPercent:-115,duration:.7,stagger:.04,ease:'power3.in'},1.9).to('#intro .ln,#intro .ct,#intro .sub',{opacity:0,duration:.4},1.9).to('#intro',{yPercent:-100,duration:1,ease:'expo.inOut'},2.4).add(()=>heroIn(),2.9);return true}
// ---------- filters on the catalog page (GET form: works without this script too)
const ff=$('#ff');if(ff){const fp=$('#fp');$('#fo').onclick=()=>openPanel(fp);$('#fx').onclick=closePanel;
const send=()=>{const p=new URLSearchParams();const many={};new FormData(ff).forEach((v,k)=>{if(v==='')return;(many[k]=many[k]||[]).push(v)});Object.keys(many).forEach(k=>p.set(k,many[k].join(',')));const q=p.toString();closePanel();leave(ff.action.split('?')[0]+(q?'?'+q:''))};
ff.addEventListener('submit',e=>{e.preventDefault();send()});$$('[data-auto]').forEach(s=>s.addEventListener('change',send))}
// ---------- boot
intro();if(A)reveal($('#app'));
if($('#hero'))initHome();
arrive();Recent.show();ROOT.classList.remove('js');ROOT.classList.add('rdy');window.V3_READY=true;
if(HAS){addEventListener('load',()=>ScrollTrigger.refresh());document.fonts&&document.fonts.ready.then(()=>ScrollTrigger.refresh())}
