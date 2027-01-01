/* CLEVER V3 · environment flags, helpers, GSAP + Lenis setup */
const $=(s,r=document)=>r.querySelector(s),$$=(s,r=document)=>[...r.querySelectorAll(s)];
const RM=matchMedia('(prefers-reduced-motion: reduce)').matches,HAS=!!window.gsap&&!!window.ScrollTrigger,A=HAS&&!RM,FINE=matchMedia('(hover:hover) and (pointer:fine)').matches;
const ROOT=document.documentElement;
if(HAS){gsap.registerPlugin(ScrollTrigger);gsap.config({nullTargetWarn:false});if(!RM)gsap.set('#mn',{yPercent:-100})}
let lenis=null,D=ROOT.classList.contains('arr')?.35:0;
if(A&&window.Lenis){lenis=new Lenis({lerp:.09});lenis.on('scroll',ScrollTrigger.update);gsap.ticker.add(t=>lenis.raf(t*1000));gsap.ticker.lagSmoothing(0)}
if(!A){ROOT.classList.add('static');ROOT.classList.remove('js','arr','intro')}
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,x=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[x]));
const fmt=n=>(Math.round(n*100)/100).toLocaleString('uk-UA').replace(/\u00a0/g,' ')+' грн';
const KINDS=['tee','polo','shirt','hoodie','jacket','trousers','shorts','dress','shoe','cap','bag','item'];
/* only http(s) and our own paths may be used as a picture or link taken from storage / API */
const safeUrl=u=>/^(https?:\/\/|\/(?!\/))/.test(String(u||''))?String(u):'';
/* small placeholder or photo for cart lines and search results (item: {image, kind, name}) */
function ph(i){const k=KINDS.includes(i.kind)?i.kind:'tee',u=safeUrl(i.image||i.image_url);return `<div class="ph sm" data-t="${(+i.id||0)%3}"><i class="gp"></i><div class="lyr l0"><svg viewBox="0 0 300 400" aria-hidden="true"><use href="/static/v3/garments.svg#${k}" width="300" height="400"/></svg></div>${u?`<img src="${esc(u)}" alt="" loading="lazy">`:''}</div>`}
/* a broken photo reveals the branded placeholder underneath it */
const noImg=t=>{const p=t.closest('.ph');if(p){p.classList.remove('has');t.remove()}};
document.addEventListener('error',e=>{if(e.target.tagName==='IMG')noImg(e.target)},true);
$$('.ph img').forEach(t=>{if(t.complete&&!t.naturalWidth&&t.currentSrc)noImg(t)}); // failed before this script ran
