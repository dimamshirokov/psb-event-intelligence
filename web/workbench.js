const role = location.pathname.startsWith('/admin') ? 'admin' : 'manager';
const pages = {
  admin: {overview:'Обзор',sources:'Источники',strategies:'Стратегии',pipeline:'Конвейер',
    signals:'Гипотезы',metrics:'Метрики',rules:'Правила',audit:'Журнал'},
  manager: {desk:'Рабочий стол',opportunities:'Возможности',radar:'Радар',calendar:'Календарь',
    risks:'Риски',companies:'Компании',tasks:'Задачи'}
};
const slug = location.pathname.split('/')[2] || Object.keys(pages[role])[0];
const names = {admin:'Администратор', manager:'Менеджер'};
const $ = (selector, root=document) => root.querySelector(selector);
const $$ = (selector, root=document) => Array.from(root.querySelectorAll(selector));
const panel = $('#panel');
const actions = $('#actions');
const dialog = $('#detail');
const detail = $('#dialog-body');
let token = sessionStorage.getItem('psb_token_' + role) || '';
let request;
let openedBy;
let lastSuccess;
const controls = new URLSearchParams(location.search);
const dateFormat = new Intl.DateTimeFormat('ru-RU',{dateStyle:'medium',timeStyle:'short',timeZone:'Europe/Moscow'});
const dayFormat = new Intl.DateTimeFormat('ru-RU',{dateStyle:'medium',timeZone:'Europe/Moscow'});
const numbers = new Intl.NumberFormat('ru-RU',{maximumFractionDigits:2});

export {role,slug,$,$$,panel,actions,detail,controls};

export const esc = (x='') => String(x ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
export const fmt = x => x == null ? '—' : numbers.format(x);
/** Название продукта или риска без служебного префикса «Риск:». */
export const noRisk = x => { const t=String(x ?? '').replace(/^Риск:\s*/i,''); return t.charAt(0).toUpperCase()+t.slice(1); };
/** Скор со знаком и цветом: продажи «+64» зелёным, риски «−8» красным. */
export const signed = (value, risk=false) => value == null ? '—' :
  '<span class="score '+(risk?'neg':'pos')+'">'+(risk?'\u2212':'+')+esc(numbers.format(Math.round(Math.abs(value))))+'</span>';
const flatten = (value, prefix='') => value && typeof value==='object' && !Array.isArray(value)
  ? Object.entries(value).flatMap(([k,v])=>flatten(v,prefix?prefix+'.'+k:k))
  : [[prefix||'значение', Array.isArray(value) ? value.map(x=>typeof x==='object'?JSON.stringify(x):x).join(', ') : value]];
/** Объект как список «параметр — значение» вместо JSON-блока. */
export const kv = (value, message='Нет данных.') => {
  const rows=flatten(value ?? {}).filter(([,v])=>v!==undefined);
  return rows.length ? '<dl class="kv">'+rows.map(([k,v])=>'<dt>'+esc(k)+'</dt><dd>'+esc(v===null||v===''?'—':typeof v==='number'?numbers.format(v):v)+'</dd>').join('')+'</dl>'
    : '<p class="muted">'+esc(message)+'</p>';
};
/** Поле поиска с лупой, как на главной. */
export function search(name, placeholder, label=placeholder) {
  return '<label class="search"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>'+
    '<input type="search" name="'+esc(name)+'" value="'+esc(controls.get(name)||'')+'" placeholder="'+esc(placeholder)+'" aria-label="'+esc(label)+'" autocomplete="off"></label>';
}
/** Сегменты в общей рамке: активный жирный с полоской. */
export const segments = (items, current, prefix) => '<div class="seg" role="group">'+items.map(([key,title,count])=>
  '<button type="button" class="'+(String(key)===String(current)?'on':'')+'" aria-pressed="'+(String(key)===String(current))+'" data-action="'+esc(prefix+':'+key)+'">'+esc(title)+
  (count!=null?' <span class="c">'+esc(numbers.format(count))+'</span>':'')+'</button>').join('')+'</div>';
export function formatDate(x, day=false) {
  if (!x) return '—';
  let normalized = typeof x === 'number' ? x*1000 : x;
  if (typeof normalized === 'string' && /^\d{4}-\d\d-\d\d \d\d:/.test(normalized)) normalized = normalized.replace(' ','T')+'Z';
  const date = new Date(normalized);
  return Number.isNaN(date.valueOf()) ? esc(x) : (day ? dayFormat : dateFormat).format(date);
}
export function link(url, label='Первоисточник') {
  try {
    const target = new URL(url);
    if (!['https:','http:'].includes(target.protocol) || target.username || target.password) return '—';
    return '<a class="detail-link" target="_blank" rel="noopener noreferrer" href="' + esc(target.href) + '">' + esc(label) + ' ↗</a>';
  } catch { return '—'; }
}
export const empty = (message='В этом срезе нет записей. Измените фильтры.') => '<p class="empty">' + esc(message) + '</p>';
export const button = (label, action, css='') => '<button class="button '+css+'" type="button" data-action="'+esc(action)+'">'+esc(label)+'</button>';
export const textButton = (label, action) => '<button class="text-button" type="button" data-action="'+esc(action)+'">'+esc(label || 'Открыть')+'</button>';
export const section = (title, body, extra='') => '<section class="section"><header class="section-head"><h2>'+esc(title)+'</h2>'+extra+'</header>'+body+'</section>';
export const kpis = rows => '<div class="section kpis">'+rows.map(([title,value,sub=''])=>'<div class="kpi"><small>'+esc(title)+'</small><span class="value '+(typeof value==='number'?'':'word')+'">'+
  (typeof value==='number'?fmt(value):esc(value ?? '—'))+'</span><small>'+esc(sub)+'</small></div>').join('')+'</div>';
export const dl = rows => '<dl>'+rows.map(([k,v])=>'<dt>'+esc(k)+'</dt><dd>'+(v ?? '—')+'</dd>').join('')+'</dl>';
export const status = (value,tone='') => '<span class="status '+tone+'">'+esc(value || 'Неизвестно')+'</span>';
export const listTable = (headers, rows, message) => rows.length ? '<div class="table-wrap" tabindex="0" role="region" aria-label="Таблица данных"><table><thead><tr>'+
  headers.map(h=>'<th scope="col">'+esc(h)+'</th>').join('')+'</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(cell=>'<td>'+(cell ?? '—')+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>' : empty(message);
export function pager(data) {
  const size=data.per_page || 25, page=data.page || 1, total=data.total || 0;
  const pages=Math.max(1,Math.ceil(total/size));
  return '<div class="pagination"><small>'+fmt(total)+' записей · страница '+fmt(page)+' / '+fmt(pages)+'</small><div class="inline">'+
    '<button class="button" type="button" data-action="page:'+Math.max(1,page-1)+'" '+(page<=1?'disabled':'')+'>Назад</button>'+
    '<button class="button" type="button" data-action="page:'+(page+1)+'" '+(page>=pages?'disabled':'')+'>Дальше</button></div></div>';
}
export function field(label,name,value='',options={}) {
  const {type='text',required=false,readonly=false,placeholder='',wide=false}=options;
  return '<label'+(wide?' class="wide"':'')+'>'+esc(label)+'<input aria-label="'+esc(label)+'" name="'+esc(name)+'" type="'+type+'" value="'+esc(value)+'" '+(required?'required ':'')+(readonly?'readonly ':'')+
    (placeholder?'placeholder="'+esc(placeholder)+'"':'')+'></label>';
}
export function choices(label,name,options,value='',wide=false) {
  return '<label'+(wide?' class="wide"':'')+'>'+esc(label)+'<select aria-label="'+esc(label)+'" name="'+esc(name)+'">'+options.map(item=>{
    const [key,title]=Array.isArray(item)?item:[item,item];
    return '<option value="'+esc(key)+'" '+(String(key)===String(value)?'selected':'')+'>'+esc(title)+'</option>';
  }).join('')+'</select></label>';
}
export function multi(label,name,options) {
  if (!options?.length) return '';
  const selected=controls.getAll(name);
  return '<details class="filter-menu"><summary>'+esc(label)+(selected.length?' · '+selected.length:'')+'</summary><div class="checkboxes">'+options.map(item=>{
    const [k,v]=Array.isArray(item)?item:[item,item];
    return '<label><input type="checkbox" name="'+esc(name)+'" value="'+esc(k)+'" '+(selected.includes(String(k))?'checked':'')+'>'+esc(v)+'</label>';
  }).join('')+'</div></details>';
}
export function dates() {
  return field('С даты','from',controls.get('from')||'',{type:'date'}) + field('По дату','to',controls.get('to')||'',{type:'date'});
}
export function formData(form) { return Object.fromEntries(new FormData(form)); }

export function setControl(name,value) {
  if (value) controls.set(name,value);
  else controls.delete(name);
}
export function syncControls() {
  history.replaceState(null,'',location.pathname+(controls.size?'?'+controls:''));
}
export function notice(message='', error=false) {
  const target=$('#notice');
  target.hidden=!message;
  target.textContent=message;
  target.classList.toggle('error',error);
}
export async function api(route, args, options={}) {
  const query=args instanceof URLSearchParams ? args.toString() : new URLSearchParams(args || {}).toString();
  const headers={};
  if (token) headers[role==='admin'?'X-PSB-Admin-Token':'X-PSB-Manager-Token']=token;
  if (options.body) headers['Content-Type']='application/json';
  const base=route.startsWith('/')?route:'/api/'+role+'/'+route;
  const response=await fetch(base+(query?'?'+query:''),{headers,signal:options.signal,method:options.body?'POST':'GET',
    body:options.body ? JSON.stringify(options.body):undefined});
  if (!response.ok) {
    const payload=await response.json().catch(()=>({}));
    const error=new Error(payload.error || 'Сервис вернул ошибку HTTP '+response.status);
    error.status=response.status;
    throw error;
  }
  return options.csv ? await response.blob() : await response.json();
}
export const post = (route,body) => api(route,null,{body});
export function modal(title,html) {
  if (!dialog.open) openedBy=document.activeElement;
  $('#dialog-title').textContent=title;
  detail.innerHTML=html;
  if (!dialog.open) dialog.showModal();
  requestAnimationFrame(()=>$('#dialog-close').focus());
}
export function closeModal() { if (dialog.open) dialog.close(); }
export function modalStatus(message='', error=false) {
  const el=$('[data-result]',detail);
  if (!el) return;
  el.textContent=message;
  el.classList.toggle('error',error);
}
export function bindActions(root,handler) {
  root.onclick=async event=>{
    const control=event.target.closest('button[data-action]');
    if (!control || !root.contains(control)) return;
    if (control.disabled) return;
    try { await handler(control.dataset.action, control); }
    catch (error) {
      if (root===detail) modalStatus(error.message,true);
      else notice(error.message,true);
    }
  };
}
export function bindFilters(form,fields,refresh) {
  if (!form) return;
  form.onsubmit=event=>{
    event.preventDefault();
    const data=new FormData(form);
    for(const key of fields) {
      controls.delete(key);
      data.getAll(key).filter(x=>String(x).trim()).forEach(x=>controls.append(key,x));
    }
    controls.delete('page');
    syncControls();
    refresh();
  };
  form.onreset=()=>{
    for(const key of fields) controls.delete(key);
    controls.delete('page');
    syncControls();
    refresh();
  };
}
export const filterButtons = '<button class="button primary" type="submit">Применить</button><button class="button subtle" type="reset">Сбросить</button>';
export async function load(render, quiet=false) {
  request?.abort();
  const controller = new AbortController();
  request=controller;
  panel.setAttribute('aria-busy','true');
  try {
    await render(controller.signal);
    if (controller.signal.aborted) return;
    lastSuccess=new Date();
    notice('Обновлено '+dateFormat.format(lastSuccess)+' МСК');
  } catch (error) {
    if (controller.signal.aborted) return;
    if (error.status===403 || error.status===401) {
      panel.innerHTML=empty('Для доступа к разделу введите токен рабочей роли.')+'<div class="section-body">'+button('Ввести токен','credentials','primary')+'</div>';
      bindActions(panel,()=>access());
      lastSuccess=undefined;
      notice(error.message,true);
    } else {
      if (!lastSuccess) panel.innerHTML=empty('Данные не загрузились. Обновите срез ещё раз.');
      notice(error.message+(lastSuccess?' · показан срез на '+dateFormat.format(lastSuccess)+' МСК':''),true);
    }
  } finally {
    if (request===controller) panel.setAttribute('aria-busy','false');
  }
}
let app;
function access() {
  modal('Доступ к АРМ', '<form id="credentials" class="stack">'+field('Токен роли '+names[role],'token',token,{type:'password'})+
    '<p class="muted">Токен хранится в этой вкладке. Его задаёт администратор сервиса.</p><div class="flow-actions"><button class="button primary">Подключить</button>'+
    button('Очистить токен','clear')+'</div></form>');
  $('#credentials',detail).onsubmit=event=>{
    event.preventDefault();
    token=event.target.elements.token.value.trim();
    if (token) sessionStorage.setItem('psb_token_' + role,token);
    else sessionStorage.removeItem('psb_token_' + role);
    closeModal();
    app.refresh();
  };
  bindActions(detail,()=>{
    token='';
    sessionStorage.removeItem('psb_token_' + role);
    closeModal();
    app.refresh();
  });
}

$('#access').onclick=access;
$('#dialog-close').onclick=closeModal;
dialog.addEventListener('close',()=>openedBy?.isConnected && openedBy.focus());
$('#navigation').innerHTML=Object.entries(pages[role]).map(([key,title])=>
  '<a href="/'+role+'/'+key+'" '+(slug===key?'aria-current="page"':'')+'>'+esc(title)+'</a>').join('');
// Менеджерская часть — главный дашборд «/», администратор — этот АРМ.
$('#role-switch').innerHTML=[['manager','/'],['admin','/admin/overview']].map(([key,href])=>'<a href="'+href+'" '+
  (role===key?'aria-current="true"':'')+'>'+esc(names[key])+'</a>').join('');
$('#page-title').textContent=names[role]+' · '+pages[role][slug];
document.title=pages[role][slug]+' · Движок событий МСП';
(role==='admin'?import('/workbench-admin.js'):import('/workbench-manager.js')).then(module=>{
  app=module;
  app.refresh();
}).catch(error=>{
  panel.innerHTML=empty('Интерфейс не загрузился. Перезагрузите страницу.');
  notice(error.message,true);
});
