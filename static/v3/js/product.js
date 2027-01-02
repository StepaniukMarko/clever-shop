/* CLEVER V3 · product page: gallery, variants, quantity, quick order, notify, reviews, share */
(function(){
const P=window.PROD,V=window.PV.variants;let qty=1,size=null,need='Оберіть розмір';
Recent.add(P.id);
// ---------- gallery
let cur=0;const lays=$$('.lay'),ths=$$('.thm button');
function show(i){if(i===cur||!lays[i])return;ths.forEach((x,j)=>x.classList.toggle('on',j===i));const l=lays[i];l.style.visibility='visible';l.style.zIndex=10;
const done=()=>{lays.forEach((x,j)=>{x.style.zIndex=0;if(j!==i)x.style.visibility='hidden'});l.style.clipPath=''};cur=i;
if(A)gsap.fromTo(l,{clipPath:'inset(100% 0 0 0)'},{clipPath:'inset(0% 0 0 0)',duration:.8,ease:'expo.inOut',overwrite:true,onComplete:()=>{if(cur===i)done()}});else done()}
ths.forEach((b,i)=>b.onclick=()=>show(i));
let sx=null;const big=$('#bigv');big.addEventListener('touchstart',e=>{sx=e.touches[0].clientX},{passive:true});big.addEventListener('touchend',e=>{if(sx==null)return;const d=sx-e.changedTouches[0].clientX;sx=null;if(Math.abs(d)>45&&lays.length>1)show((cur+(d>0?1:-1)+lays.length)%lays.length)},{passive:true});
const lb=$('#lbx');if(lb){let k=0;const im=$('img',lb),fr=$('.fr',lb);const set=i=>{k=(i+P.images.length)%P.images.length;fr.classList.remove('z');im.src=P.images[k]};
$('#zm').onclick=()=>{set(cur);$$('.nv',lb).forEach(b=>b.hidden=P.images.length<2);lb.showModal()};$$('.nv',lb).forEach(b=>b.onclick=()=>set(k+ +b.dataset.d));im.onclick=()=>fr.classList.toggle('z');
lb.addEventListener('keydown',e=>{if(e.key==='ArrowLeft')set(k-1);if(e.key==='ArrowRight')set(k+1)})}
$$('dialog').forEach(d=>d.addEventListener('click',e=>{if(e.target===d||e.target.closest('[data-close]'))d.close()}));
// ---------- size / colour
const price=()=>window.PV.selected?window.PV.selected.price:P.price;
function paint(){const sel=window.PV.selected,t=fmt(price());if(sel||!P.managed){if($('#pv-price')&&sel)$('#pv-price').textContent=t;if($('#pv-price-sticky')&&sel)$('#pv-price-sticky').textContent=t}
const max=sel?Math.min(10,sel.stock):P.managed?10:Math.max(1,Math.min(10,P.stock));qty=Math.max(1,Math.min(qty,max));if($('#qv')){$('#qv').textContent=qty;$('#ap').textContent=fmt(price()*qty);$('#qp').disabled=qty>=max;$('#qm').disabled=qty<2}}
const radio=(box,make)=>{box.addEventListener('keydown',e=>{const d={ArrowRight:1,ArrowDown:1,ArrowLeft:-1,ArrowUp:-1}[e.key];if(!d)return;e.preventDefault();const b=$$('button:not(:disabled)',box),i=b.indexOf(document.activeElement);b[(i+d+b.length)%b.length].focus()})};
const notify=$('#ntf');function ask(label){if(!notify)return;$('#ntfs').textContent=label;notify.dataset.size=label;notify.hidden=false;$('#ntfc').focus()}
const root=$('#pv-root');
if(root&&V.length){const colors=[...new Set(V.map(v=>v.color).filter(Boolean))],labels=[...new Set(V.map(v=>v.label))],st={c:colors.length===1?colors[0]:null,l:labels.length===1&&!labels[0]?'':null};
const inC=v=>!st.c||v.color===st.c,cb=$('#pv-colors'),sb=$('#pv-sizes'),so=$('#pv-stock');if(colors.length>1)$('#pv-color-block').hidden=false;if(labels.length===1&&!labels[0])sb.previousElementSibling.hidden=sb.hidden=true;radio(cb);radio(sb);
need=colors.length>1?'Оберіть колір і розмір':'Оберіть розмір';
function draw(focus){const m=V.find(v=>inC(v)&&v.label===st.l&&v.in_stock);window.PV.selected=m&&(!colors.length||st.c)?m:null;
cb.textContent='';if(colors.length>1)colors.forEach(c=>{const vs=V.filter(v=>v.color===c),ok=vs.some(v=>v.in_stock),b=document.createElement('button');b.type='button';b.className='pv-color-btn'+(st.c===c?' on':'');b.disabled=!ok;b.setAttribute('role','radio');b.setAttribute('aria-checked',String(st.c===c));
if(/^#[0-9a-f]{6}$/i.test(vs[0].hex||'')){const i=document.createElement('i');i.className='sw1';i.style.background=vs[0].hex;b.appendChild(i)}b.appendChild(document.createTextNode(c));b.onclick=()=>{st.c=c;if(!V.some(v=>v.color===c&&v.label===st.l&&v.in_stock))st.l=null;draw(['c',c])};cb.appendChild(b);if(focus&&focus[0]==='c'&&focus[1]===c)b.focus()});
sb.textContent='';labels.forEach(l=>{if(!l)return;const ok=V.some(v=>v.label===l&&inC(v)&&v.in_stock),b=document.createElement('button');b.type='button';b.className='pv-size-btn'+(st.l===l?' on':'')+(ok?'':' off');b.setAttribute('role','radio');b.setAttribute('aria-checked',String(st.l===l));b.textContent=l;if(!ok)b.title='Повідомити про наявність';
b.onclick=()=>{if(!ok)return ask((st.c?st.c+' ':'')+l);st.l=l;if(notify)notify.hidden=true;draw(['l',l])};sb.appendChild(b);if(focus&&focus[0]==='l'&&focus[1]===l){b.focus();if(A)gsap.fromTo(b,{scale:.9},{scale:1,duration:.5,ease:'back.out(3)'})}});
const s=window.PV.selected;so.className='pvs'+(s?(s.stock<=3?' low':' ok'):'');so.textContent=s?(s.stock<=3?'Залишилось '+s.stock+' шт':'В наявності: '+s.stock+' шт'):need;paint()}
draw()}
const lg=$('#lg-sizes');if(lg){radio(lg);$$('button',lg).forEach(b=>b.onclick=()=>{if(b.classList.contains('off'))return ask(b.dataset.s);size=b.dataset.s;if(notify)notify.hidden=true;$$('button',lg).forEach(x=>{x.classList.toggle('on',x===b);x.setAttribute('aria-checked',String(x===b))});if(A)gsap.fromTo(b,{scale:.9},{scale:1,duration:.5,ease:'back.out(3)'})})}
function pick(){const b={id:P.id,name:P.name,brand:P.brand,image:P.image,kind:P.kind,url:P.url},s=window.PV.selected;if(P.managed)return s?Object.assign(b,{variant_id:s.id,size:s.label,color:s.color||'',price:s.price}):null;if(P.needs_size&&!size)return null;return Object.assign(b,{size:size||'',price:P.price})}
function shake(){toast(need);const z=$('.szs:not([hidden])');if(z){if(A)gsap.fromTo('.info .szs',{x:-8},{x:0,duration:.6,ease:'elastic.out(1,.3)'});z.scrollIntoView({block:'center',behavior:RM?'auto':'smooth'})}}
if($('#addb')){$('#qm').onclick=()=>{qty--;paint()};$('#qp').onclick=()=>{qty++;paint()};
const add=from=>{const i=pick();i?Cart.add(i,qty,from):shake()};$('#addb').onclick=e=>add(e.currentTarget);$('#sabb').onclick=e=>add(e.currentTarget);
if(HAS)ScrollTrigger.create({trigger:'#addb',start:'bottom top',onEnter:()=>$('#sab').classList.add('on'),onLeaveBack:()=>$('#sab').classList.remove('on')});paint()}
const rid=requestId();
const post=(u,b)=>fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}).then(r=>r.json().catch(()=>({})).then(j=>{if(!r.ok)throw Object.assign(new Error(j.error||(r.status===429?'Забагато спроб. Зачекайте хвилину.':'Не вдалося. Спробуйте пізніше.')),{status:r.status});return j}));
// ---------- quick order
const qd=$('#qod');if(qd){const f=$('#qof'),ph=$('#qop'),er=$('.er',f);ph.addEventListener('focus',()=>{if(!ph.value)ph.value='+380 '});ph.addEventListener('input',()=>{ph.value=UAPhone.format(ph.value)});
$('#q1').onclick=()=>{const i=pick();if(!i)return shake();er.textContent='';$('#qosel').textContent=[P.name,i.color,i.size&&'розмір '+i.size,fmt(i.price)].filter(Boolean).join(' · ');qd.showModal()};
f.onsubmit=e=>{e.preventDefault();const i=pick(),tel='+'+ph.value.replace(/\D/g,''),b=$('.btn:not(.o)',f);if(!/^\+380\d{9}$/.test(tel)){er.textContent='Вкажіть повний номер телефону';ph.focus();return}b.disabled=true;er.textContent='';
post('/api/quick-order',{request_id:rid,product_id:P.id,name:f.name.value.trim(),phone:tel,size:i.size||'',variant_id:i.variant_id||undefined}).then(r=>{f.innerHTML='<h2>Замовлення №'+esc(r.order_id)+' прийнято</h2><p>Менеджер зателефонує вам, щоб підтвердити деталі.</p><div class="dlb"><button type="button" class="btn" data-close>Добре</button></div>'}).catch(x=>{er.textContent=x.message;b.disabled=false})}}
// ---------- notify about a size
if(notify)notify.onsubmit=e=>{e.preventDefault();const c=$('#ntfc'),s=$('[role=status]',notify);post('/api/notify',{product_id:P.id,size:notify.dataset.size,contact:c.value.trim().replace(/^\+380[\s\d]+$/,x=>x.replace(/\s/g,''))}).then(r=>{s.textContent=r.message;c.value=''}).catch(x=>{s.textContent=x.message})};
// ---------- reviews: text written by customers is always inserted as TEXT, never as HTML
const rl=$('#rvl');function reviews(){fetch('/api/products/'+P.id+'/reviews').then(r=>r.json()).then(l=>{rl.textContent='';if(!l.length){const p=document.createElement('p');p.textContent='Будьте першим, хто поділиться враженням.';rl.appendChild(p)}
l.forEach(r=>{const d=document.createElement('article'),n=Math.max(1,Math.min(5,+r.rating||1));const add=(t,c,x)=>{const e=document.createElement(t);e.className=c;e.textContent=x;d.appendChild(e);return e};add('div','sr2','★'.repeat(n)+'☆'.repeat(5-n)).setAttribute('aria-label',n+' з 5');add('b','',r.name);if(r.verified)add('span','tg','Підтверджена покупка');if(r.comment)add('p','',r.comment);add('small','',r.created_at);rl.appendChild(d)});if(HAS)ScrollTrigger.refresh()}).catch(()=>{})}
reviews();const rd=$('#rvd');if(rd){$('#rvo').onclick=()=>rd.showModal();$('#rvf').onsubmit=e=>{e.preventDefault();const f=e.target,er=$('.er',f);er.textContent='';post('/api/products/'+P.id+'/reviews',{rating:+f.rating.value,comment:f.comment.value.trim()}).then(()=>{rd.close();f.reset();toast('Дякуємо за відгук');reviews()}).catch(x=>{er.textContent=x.message})}}
// ---------- share
$('#shr').onclick=()=>{const u=location.origin+P.url;if(navigator.share)navigator.share({title:P.name,url:u}).catch(()=>{});else if(navigator.clipboard)navigator.clipboard.writeText(u).then(()=>toast('Посилання скопійовано'),()=>prompt('Посилання на товар',u));else prompt('Посилання на товар',u)};
})();
