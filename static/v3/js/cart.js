/* CLEVER V3 · cart (persisted, re-priced by the server), wishlist, recently viewed, drawer, toast, search, newsletter */
const store={get(k,d){try{const v=JSON.parse(localStorage.getItem(k));return v==null?d:v}catch(e){return d}},set(k,v){try{localStorage.setItem(k,JSON.stringify(v))}catch(e){}}};
/* random id of one order form: if the same submission arrives twice, the server returns the first order instead of a second one */
const requestId=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
const fire=n=>document.dispatchEvent(new CustomEvent(n));
/* The browser cart is only a list of wishes: id, variant, size, quantity. Prices shown here come from /api/cart/validate; the order itself
   is calculated by the server from the database. Storage key and item format are the same as before V3, so existing carts survive. */
const Cart={items:[],server:null,
  key:i=>String(i.id)+'|'+String(i.variant_id||'')+'|'+String(i.size||''),
  load(){const a=store.get('cart',[]);this.items=(Array.isArray(a)?a:[]).filter(i=>i&&/^\d+$/.test(String(i.id))).map(i=>Object.assign({},i,{quantity:Math.max(1,Math.min(10,parseInt(i.quantity,10)||1)),price:+i.price||0}))},
  save(){store.set('cart',this.items);this.paint();fire('cart:change')},
  price(i){const s=this.server;return s&&s.ok&&s.by[this.key(i)]!=null?s.by[this.key(i)]:i.price},
  add(item,q=1,from){const e=this.items.find(x=>this.key(x)===this.key(item));if(e){e.quantity=Math.min(10,e.quantity+q);e.price=item.price}else this.items.push(Object.assign({},item,{quantity:Math.min(10,q)}));
    this.save();toast('Додано в кошик'+(item.size?' · розмір '+item.size:''));if(A&&from)fly(from);
    if(window.gtag)gtag('event','add_to_cart',{currency:'UAH',value:item.price*q,items:[{item_id:item.id,item_name:item.name,item_brand:item.brand,price:item.price,quantity:q}]})},
  qty(k,d){const i=this.items.findIndex(x=>this.key(x)===k);if(i<0)return;this.items[i].quantity+=d;if(this.items[i].quantity<1)this.items.splice(i,1);else this.items[i].quantity=Math.min(10,this.items[i].quantity);this.save();this.check()},
  remove(k){this.items=this.items.filter(x=>this.key(x)!==k);this.save();this.check()},
  clear(){this.items=[];this.server=null;store.set('cart',[]);this.paint()},
  validate(){if(!this.items.length){this.server=null;return Promise.resolve(null)}
    return fetch('/api/cart/validate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items:this.items.map(i=>({id:i.id,variant_id:i.variant_id||undefined,size:i.size||'',quantity:i.quantity}))})})
      .then(r=>r.json()).then(d=>{if(d.ok){const by={};d.lines.forEach(l=>{by[String(l.id)+'|'+String(l.variant_id||'')+'|'+String(l.size||'')]=l.price});this.server={ok:true,by,total:d.total}}else this.server={ok:false,error:d.error};return this.server}).catch(()=>null)},
  check(){return this.validate().then(()=>this.paint())},
  paint(){const n=this.items.reduce((a,i)=>a+i.quantity,0),t=this.items.reduce((a,i)=>a+i.quantity*this.price(i),0),F=5000,bad=this.server&&!this.server.ok;
    $('#cn').textContent=n;$('#cb').setAttribute('aria-label','Кошик, товарів: '+n);$('#tot').textContent=fmt(t);$('#pg').style.width=Math.min(100,t/F*100)+'%';
    $('#free').textContent=!n?'':t>=F?'Доставка безкоштовна':'До безкоштовної доставки: '+fmt(F-t);
    const go=$('#goco');go.classList.toggle('off',!n||!!bad);go.setAttribute('aria-disabled',String(!n||!!bad));
    $('#items').innerHTML=n?this.items.map(i=>{const k=esc(this.key(i)),u=safeUrl(i.url)||'/product/'+encodeURIComponent(i.id);return `<div class="it">${ph(i)}<div><div class="lb">${esc(i.brand||'')}</div><a class="nm" href="${esc(u)}">${esc(i.name)}</a><div class="mt">${[i.color,i.size&&'Розмір '+i.size].filter(Boolean).map(esc).join(' · ')}</div><div class="stp"><button type="button" data-q="-1" data-k="${k}" aria-label="Менше">−</button><span>${i.quantity}</span><button type="button" data-q="1" data-k="${k}" aria-label="Більше"${i.quantity>9?' disabled':''}>+</button></div></div><div class="r"><b>${fmt(this.price(i)*i.quantity)}</b><button type="button" data-rm="${k}">Видалити</button></div></div>`}).join('')+(bad?`<p class="er on" role="alert">${esc(this.server.error||'Перевірте кошик')}</p>`:'')
      :'<div class="emp"><p>Кошик порожній.</p><a class="btn o" href="/catalog">До каталогу</a></div>'}
};
function fly(el){const a=el.getBoundingClientRect(),b=$('#cn').getBoundingClientRect(),d=document.createElement('div');d.className='dot2';document.body.appendChild(d);gsap.fromTo(d,{x:a.left+a.width/2,y:a.top+a.height/2,scale:1},{x:b.left+b.width/2,y:b.top+b.height/2,scale:.4,duration:.8,ease:'power3.inOut',onComplete:()=>{d.remove();gsap.fromTo('#cn',{scale:1.6},{scale:1,duration:.6,ease:'elastic.out(1,.4)'})}})}
let tt;function toast(m){const e=$('#toast');e.textContent=m;e.classList.add('on');clearTimeout(tt);tt=setTimeout(()=>e.classList.remove('on'),2600)}
/* side panels: cart (right) and filters (left) */
let panel=null,back=null;
function openPanel(p){if(panel)closePanel();panel=p;back=document.activeElement;p.inert=false;p.classList.add('on');$('#ov').classList.add('on');lenis?lenis.stop():0;document.body.classList.add('lock');const f=$('button,a[href],input',p);f&&f.focus({preventScroll:true})}
function closePanel(){if(!panel)return;const p=panel;panel=null;p.classList.remove('on');p.inert=true;$('#ov').classList.remove('on');document.body.classList.remove('lock');lenis&&lenis.start();if(back&&back.isConnected)back.focus({preventScroll:true})}
function drawer(o){if(!o)return closePanel();Cart.paint();openPanel($('#dr'));if(A)gsap.from('#items .it',{x:40,opacity:0,stagger:.07,duration:.6,delay:.25,ease:'power3.out'});Cart.check()}
$('#dr').inert=true;$('#cb').onclick=()=>drawer(1);$('#cx').onclick=$('#ov').onclick=closePanel;
$('#dr').addEventListener('click',e=>{const b=e.target.closest('button');if(b&&b.dataset.q)Cart.qty(b.dataset.k,+b.dataset.q);else if(b&&b.dataset.rm)Cart.remove(b.dataset.rm)});
$('#goco').addEventListener('click',e=>{if(e.currentTarget.classList.contains('off')){e.preventDefault();e.stopPropagation()}});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){closePanel();if(window.menuOpen&&menuOpen())menu(false);search(false)}
  if(e.key==='Tab'&&panel){const f=$$('a[href],button:not([disabled]),input:not([disabled]),select,textarea',panel).filter(x=>x.offsetParent);if(!f.length)return;if(e.shiftKey&&document.activeElement===f[0]){e.preventDefault();f[f.length-1].focus()}else if(!e.shiftKey&&document.activeElement===f[f.length-1]){e.preventDefault();f[0].focus()}}});
document.addEventListener('click',e=>{const b=e.target.closest('[data-add]');if(b){e.preventDefault();Cart.add(JSON.parse(b.dataset.add),1,b)}
  const w=e.target.closest('[data-wish]');if(w){e.preventDefault();Wish.toggle(+w.dataset.wish)}});
/* wishlist */
const Wish={ids(){const a=store.get('wishlist',[]);return Array.isArray(a)?a.map(Number).filter(Boolean):[]},
  toggle(id){let a=this.ids();const on=!a.includes(id);a=on?[id,...a].slice(0,24):a.filter(x=>x!==id);store.set('wishlist',a);this.paint();toast(on?'Додано в обране':'Видалено з обраного');fire('wish:change')},
  keep(ids){store.set('wishlist',this.ids().filter(x=>ids.includes(x)));this.paint()},
  paint(){const a=this.ids();$$('[data-wish]').forEach(b=>{const on=a.includes(+b.dataset.wish);b.classList.toggle('on',on);b.setAttribute('aria-pressed',String(on));const t=$('.wt',b);if(t)t.textContent=on?'В обраному':'В обране'});$$('.wn').forEach(x=>{x.textContent=a.length;x.hidden=!a.length})}};
/* server-rendered cards for a list of ids: current prices and stock */
function cards(ids){return fetch('/api/cards?ids='+ids.join(',')).then(r=>{if(!r.ok)throw new Error();return r.text()}).then(h=>{const t=document.createElement('template');t.innerHTML=h;return [...t.content.querySelectorAll('.card')]})}
const Recent={ids(){const a=store.get('recentlyViewed',[]);return (Array.isArray(a)?a:[]).map(x=>+(x&&x.id||x)).filter(Boolean)},
  add(id){store.set('recentlyViewed',[id,...this.ids().filter(x=>x!==id)].slice(0,8))},
  show(){const s=$('[data-recent]');if(!s)return;const ids=this.ids().filter(x=>x!==+s.dataset.recent).slice(0,4);if(!ids.length)return;cards(ids).then(n=>{if(!n.length)return;const g=$('.gr',s);n.forEach(x=>g.appendChild(x));s.hidden=false;Wish.paint();bind(g);if(HAS)ScrollTrigger.refresh()}).catch(()=>{})}};
/* header search */
let st,sn=0;function search(o){const p=$('#sp');if(o===!p.hidden)return;p.hidden=!o;$('#sb').setAttribute('aria-expanded',String(o));if(o)$('#sq').focus()}
$('#sb').onclick=()=>search($('#sp').hidden);
$('#sq').addEventListener('input',e=>{clearTimeout(st);const q=e.target.value.trim(),r=$('#sr');if(q.length<2){r.innerHTML='';return}
  st=setTimeout(()=>{const n=++sn;fetch('/api/search?q='+encodeURIComponent(q)).then(x=>{if(!x.ok)throw new Error();return x.json()}).then(l=>{if(n!==sn)return;
    r.innerHTML=l.length?l.slice(0,6).map(p=>`<a href="${esc(safeUrl(p.url)||'/product/'+p.id)}">${ph(p)}<span><small class="lb">${esc(p.brand)}</small>${esc(p.name)}<em>${p.state==='out'?'Немає в наявності':''}</em></span><b>${p.price_from?'від ':''}${fmt(p.price)}</b></a>`).join('')+`<a class="all" href="/catalog?q=${encodeURIComponent(q)}">Усі результати →</a>`:'<p>Нічого не знайдено</p>'}).catch(()=>{r.innerHTML='<p>Пошук тимчасово недоступний</p>'})},250)});
document.addEventListener('click',e=>{if(!$('#sp').hidden&&!e.target.closest('#sp,#sb'))search(false)});
/* newsletter */
$('#nl').onsubmit=e=>{e.preventDefault();const f=e.target,s=$('[role=status]',f),b=$('button',f);b.disabled=true;s.textContent='';
  fetch('/api/subscribe',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:f.email.value.trim(),source:'footer'})}).then(r=>r.json().then(j=>{if(!r.ok)throw new Error(j.error);s.textContent=j.message||'Дякуємо за підписку';f.reset()})).catch(x=>{s.textContent=x.message||'Не вдалося підписатися. Спробуйте пізніше.'}).finally(()=>{b.disabled=false})};
Cart.load();Cart.paint();Wish.paint();
/* another tab changed the cart or the wishlist */
addEventListener('storage',e=>{if(e.key==='cart'){Cart.load();Cart.paint();fire('cart:change')}if(e.key==='wishlist')Wish.paint()});
