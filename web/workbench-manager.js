import {
  $, $$, slug, panel, actions, detail, controls, esc, fmt, formatDate, link, empty, button, textButton,
  section, kpis, dl, status, listTable, pager, field, choices, multi, dates, formData, setControl,
  syncControls, notice, api, post, modal, closeModal, modalStatus, bindActions, bindFilters, filterButtons, load
} from './workbench.js';

const bucketLabels={NOW:'Связаться сейчас',CLARIFY:'Уточнить потребность',FUTURE:'Будущие',WATCH:'Слабые сигналы',
  REVIEW_RISK:'Проверить риск',CLOSED:'Закрыто',RETRACTED:'Отозвано'};
const workLabels={in_progress:'В работе',contacted:'Связались',clarify:'На уточнении',deferred:'Отложено',closed:'Закрыто',unassigned:'Не взято'};
const factLabels={plan:'План',fact:'Факт',cancelled:'Отмена',unknown:'Не определено'};
const roles={subject:'Участник события',supplier:'Поставщик',customer:'Заказчик',contractor:'Подрядчик',winner:'Победитель',borrower:'Заёмщик',founder:'Учредитель',issuer:'Эмитент'};
const graphLabels={fact:'Факт',verification:'Проверка',hypothesis:'Гипотеза',product:'Продукт',risk:'Риск'};
const graphStates={validated:'Подтверждён',needs_evidence:'Нужно уточнить',supported:'Подтверждена',
  active:'Действует',retracted:'Отозван',refuted:'Опровергнута',...bucketLabels};
const hypothesisLabels={supported:'Подтверждённое наблюдение',needs_evidence:'Нужны доказательства',open:'Открыта',
  refuted:'Опровергнута',expired:'Истекла',closed:'Закрыта'};
const reasons={product_need:'Потребность в продукте',entity_and_fact:'Компания и факт'};
const scenarioLabels={contract:'Контракт',production:'Производство',food_service:'Общепит'};
const calStatuses={current_offer:'Есть предложение',future_hypothesis:'Будущая возможность',closed:'Закрыто'};
const amount = number => number == null ? 'Сумма неизвестна' : fmt(number)+' ₽';
const cell = x => esc(x ?? '—');
const regionLabel = x => x && x!=='unknown' ? x : 'Не определён';
const tone = key => ({NOW:'now',CLARIFY:'warn',FUTURE:'',WATCH:'warn',REVIEW_RISK:'bad',CLOSED:'',RETRACTED:'bad'})[key]||'';
const eventLabel = value => latest?.facets?.event_labels?.[value] || value;
const filters = ['q','region','product','event_type','stage','category','source','work_state','okved','from','to','date_by',
  'amount_from','amount_to','amount_unknown','risk','sort','kind'];
const lists = new Set(['desk','opportunities','risks','tasks']);
let latest;
let openCompany;
let companyRequest;

export function refresh(quiet=false) {
  actions.innerHTML=button('Обновить','refresh')+(['desk','opportunities','companies'].includes(slug)?button('Пример цепочки','demo'):'');
  bindActions(actions,action);
  return load(async signal=>{
    const route={desk:'opportunities',risks:'opportunities',companies:'relations'}[slug]||slug;
    const params=new URLSearchParams(controls);
    if (slug==='risks') { params.set('kind','risk'); params.delete('bucket'); }
    if (slug==='desk'&&!params.has('per_page')) params.set('per_page','12');
    if (slug==='tasks') params.set('scope','all');
    const data=await api(route,params,{signal});
    if (signal.aborted) return;
    latest=data;
    panel.innerHTML=lists.has(slug)?queue(data):({radar,calendar,companies})[slug](data);
    bindActions(panel,action);
    const fields = lists.has(slug)?filters:slug==='radar'?['state','region','inn','event_type','source','from','to']:
      slug==='calendar'?['inn','region','product','state']:['inn'];
    bindFilters($('#filters',panel),fields,refresh);
    if (slug==='companies') $('#company-find',panel).onsubmit=event=>{
      event.preventDefault();
      const {inn}=formData(event.target);
      dossier(inn);
    };
  },quiet);
}
function rowButton(title,index) { return textButton(title,'company-row:'+index); }
function queue(d) {
  const regions=d.facets.region.map(key=>[key,regionLabel(key)]);
  const events=d.facets.event_type.map(key=>[key,eventLabel(key)]);
  const options = [['','Операционный приоритет'],['score','Балл приоритета'],['date','Дата события'],['amount','Сумма'],['confidence','Достоверность']];
  const tabs=slug==='risks'||slug==='tasks'?'':'<div class="tabs" aria-label="Очереди контакта">'+
    [['','Все активные'],...Object.entries(bucketLabels)].map(([key,title])=>
      '<button class="button" type="button" aria-pressed="'+(key===(controls.get('bucket')||''))+'" data-action="bucket:'+key+'">'+esc(title)+
      (key?' · '+fmt(d.counts[key]):'')+'</button>').join('')+'<a class="button" href="/manager/radar">Радар гипотез ↗</a></div>';
  const mainFilters=field('Компания или ИНН','q',controls.get('q')||'',{placeholder:'Введите название или ИНН'})+
    multi('Регион','region',regions)+multi(slug==='risks'?'Вид риска':'Продукт','product',d.facets.product)+
    multi('Событие','event_type',events)+choices('Сортировка','sort',options,controls.get('sort')||'')+
    (slug==='tasks'?choices('Тип задачи','kind',[['product','Продажи'],['risk','Риски']],controls.get('kind')||'product'):'');
  const extraFilters=multi('Стадия','stage',d.facets.stage.map(key=>[key,factLabels[key]||key]))+
    multi('Категория МСП','category',d.facets.category)+multi('Источник','source',d.facets.source)+
    multi('Статус работы','work_state',Object.entries(workLabels))+field('Префикс ОКВЭД','okved',controls.get('okved')||'')+
    choices('Поиск по дате','date_by',[['event','Событие'],['detected','Первый сбор документа']],controls.get('date_by')||'event')+
    dates()+field('Сумма от, ₽','amount_from',controls.get('amount_from')||'',{type:'number'})+
    field('Сумма до, ₽','amount_to',controls.get('amount_to')||'',{type:'number'})+
    choices('Неизвестная сумма','amount_unknown',[['','По диапазону'],['1','Включить неизвестные']],controls.get('amount_unknown')||'')+
    choices('Риски компании','risk',[['','Любые'],['yes','Есть активные'],['no','Активных нет']],controls.get('risk')||'');
  const selected=[...controls.entries()].filter(([key])=>filters.includes(key));
  const chips=selected.length?'<div class="inline">'+selected.map(([key,value])=>
    button((key==='event_type'?eventLabel(value):key==='region'?regionLabel(value):value)+' ×','remove:'+key+':'+encodeURIComponent(value),'subtle')).join('')+'</div>':'';
  const summaries=slug==='desk'?'<div class="manager-summary">'+kpis([
    ['Связаться сейчас',d.counts.NOW,'Подтверждён повод для контакта'],['На уточнение',d.counts.CLARIFY,'Нужны параметры потребности'],
    ['Будущие',d.counts.FUTURE,'Вернуться к следующему этапу'],['Проверить риск',d.counts.REVIEW_RISK,'Условия перед продуктовым контактом']
  ])+'</div>':'';
  const hint = d.read_only?'<p class="notice">Просмотр без токена менеджера. Для сохранения задач нужен токен рабочего АРМ.</p>':'';
  return '<div class="stack">'+hint+summaries+tabs+
    '<form id="filters" class="stack"><div class="filters">'+mainFilters+filterButtons+'</div>'+
    '<details class="section"><summary class="section-body">Дополнительные фильтры</summary><div class="filters">'+extraFilters+
    '<button class="button" type="submit">Применить фильтры</button></div></details></form>'+chips+
    section(slug==='tasks'?'Задачи менеджера':slug==='risks'?'Риск-сигналы':'Приоритетные рекомендации',
      listTable(['Компания / ИНН','Регион / ОКВЭД','Событие','Продукт или риск','Контакт','Основание','Риск / работа'],
        d.items.map((row,index)=>[
          rowButton(row.company_name||row.inn,index)+'<small class="mono">'+cell(row.inn)+'</small>',
          cell(regionLabel(row.region))+'<small>'+cell(row.okved||'ОКВЭД неизвестен')+'</small>',
          cell(eventLabel(row.event_type))+'<small>'+cell(factLabels[row.assertion]||'Стадия неизвестна')+' · '+formatDate(row.event_date,true)+'</small>',
          cell(row.product)+'<small>Балл приоритета '+fmt(row.priority_score)+'</small>',
          status(bucketLabels[row.contact_priority],tone(row.contact_priority))+'<small>'+(!row.action_due_at?'Срок из источника неизвестен':formatDate(row.action_due_at,true))+'</small>',
          cell(row.urgency_reason)+'<small>'+cell(row.source)+' · '+amount(row.amount)+'</small>',
          (row.risk_count?status('Риски: '+row.risk_count,'bad'):'—')+'<small>'+cell(workLabels[row.work_state])+'</small>'
        ]),slug==='tasks'?'Задач в этом срезе нет. Откройте рекомендацию, чтобы взять её в работу.':
          'В этой очереди нет рекомендаций. Проверьте другой статус или измените фильтры.')+pager(d),
      '<small>Счётчики вкладок учитывают текущие фильтры</small>')+'</div>';
}
function radar(d) {
  return '<div class="stack"><form id="filters" class="filters">'+
    choices('Состояние','state',[['','Все'],...Object.entries(hypothesisLabels)],controls.get('state')||'')+
    field('Регион','region',controls.get('region')||'')+field('ИНН','inn',controls.get('inn')||'')+
    field('Код события','event_type',controls.get('event_type')||'')+field('Источник','source',controls.get('source')||'')+dates()+filterButtons+'</form>'+
    section('Что стоит проверить',listTable(['Компания / тема','Регион','Состояние','Следующий шаг','Повторная проверка'],
      d.items.map((h,i)=>[
        textButton(h.actor||scenarioLabels[h.scenario]||h.scenario||h.inn,'hypothesis:'+i),cell(regionLabel(h.region)),
        status(hypothesisLabels[h.state]||h.state,h.state==='supported'?'good':'warn'),cell(h.next_action),
        formatDate(h.verification.find(v=>v.next_at)?.next_at)
      ]),'В этом срезе гипотез пока нет.')+pager(d))+'</div>';
}
function calendar(d) {
  const controlsForm='<form id="filters" class="filters">'+field('ИНН','inn',controls.get('inn')||'')+field('Регион','region',controls.get('region')||'')+
    field('Продукт','product',controls.get('product')||'')+choices('Состояние','state',[['','Все'],...Object.entries(calStatuses)],controls.get('state')||'')+filterButtons+'</form>';
  const stages = d.items.flatMap(row=>row.timeline.map(stage=>({row,stage})));
  const withDates=stages.filter(x=>x.stage.date).sort((a,b)=>a.stage.date.localeCompare(b.stage.date));
  const noDates=stages.filter(x=>!x.stage.date);
  const items = (rows, message)=>listTable(['Компания / проект','Этап','Дата','Основание','Состояние'],rows.map(({row,stage})=>[
    textButton(row.company||row.inn,'company:'+row.inn)+'<small>'+cell(row.project_id)+'</small>',cell(stage.stage),
    formatDate(stage.date,true),stage.date_basis?link(row.evidence,stage.date_basis):cell(stage.condition),status(calStatuses[row.status]||row.status)
  ]),message);
  return '<div class="stack">'+(d.enabled?controlsForm:empty('Календарь проектов выключен в настройках пилота.'))+
    (d.enabled?section('Этапы с датами из документов',items(withDates,'Подтверждённых дат в этом срезе нет.'))+
    section('Срок неизвестен',items(noDates,'Этапов без даты в этом срезе нет.')+pager(d)):'')+'</div>';
}
function companies(d) {
  return '<div class="stack"><form id="company-find" class="filters">'+field('ИНН компании','inn','',{required:true,placeholder:'10 или 12 цифр'})+
    '<button class="button primary" type="submit">Открыть досье</button></form>'+
    section('Связи заказчиков и поставщиков',d.enabled?'<form id="filters" class="filters">'+field('ИНН стороны договора','inn',controls.get('inn')||'')+filterButtons+'</form>'+
      listTable(['Заказчик','Поставщик','Контракт','Дата','Основание'],d.items.map(r=>[
        textButton(r.customer||r.customer_inn,'company:'+r.customer_inn),textButton(r.supplier||r.supplier_inn,'company:'+r.supplier_inn),
        cell(r.contract_id),formatDate(r.contract_date,true),link(r.evidence_url,r.basis)
      ]),'В выбранном срезе нет подтверждённых связей.')+pager(d):empty('Связи по контрактам выключены в настройках пилота. Поиск досье по ИНН доступен.'))+'</div>';
}
function graphBlock(graph, firstId) {
  if (!graph.nodes.length) return empty('Для этой компании пока нет цепочки доказательств.');
  const nodes=new Map(graph.nodes.map(node=>[node.id,node]));
  const outgoing=new Map(graph.nodes.map(node=>[node.id,[]]));
  const sources=new Set(graph.edges.map(edge=>edge.to));
  graph.edges.forEach(edge=>outgoing.get(edge.from)?.push(edge));
  const paths=[];
  function walk(id,steps=[],seen=new Set()) {
    if (!nodes.has(id)||seen.has(id)||paths.length>=25) return;
    const visited=new Set(seen).add(id);
    const next=outgoing.get(id).filter(edge=>!visited.has(edge.to)&&nodes.has(edge.to));
    if(!next.length) paths.push([...steps,{id}]);
    else next.forEach(edge=>walk(edge.to,[...steps,{id,edge}],visited));
  }
  graph.nodes.filter(node=>!sources.has(node.id)).forEach(node=>walk(node.id));
  const used=new Set(paths.flatMap(path=>path.map(item=>item.id)));
  graph.nodes.filter(node=>!used.has(node.id)).forEach(node=>paths.push([{id:node.id}]));
  function nodeButton(node) {
    return '<button type="button" class="node '+esc(node.kind)+'" aria-pressed="'+(node.id===firstId)+'" data-action="node:'+esc(node.id)+'">'+
      '<small>'+cell(graphLabels[node.kind]||node.kind)+'</small>'+cell(node.kind==='fact'?eventLabel(node.title):node.title)+
      '<small>'+cell(graphStates[node.state]||node.state)+'</small></button>';
  }
  return '<div class="section-body stack"><div class="graph" role="group" aria-label="Причинно-следственная цепочка">'+
    paths.map(path=>'<div class="graph-path">'+path.map(({id,edge})=>nodeButton(nodes.get(id))+
      (edge?'<span class="graph-edge '+esc(edge.type)+'"><span aria-hidden="true">→</span><small>'+cell(edge.rule_id||edge.label)+'</small></span>':'')).join('')+'</div>').join('')+
    '</div><div id="node-info" aria-live="polite"></div>'+
    '<details><summary>Все связи цепочки</summary>'+listTable(['От','Связь','К','Условие'],graph.edges.map(edge=>[
      cell(nodes.get(edge.from)?.title),cell(edge.label),cell(nodes.get(edge.to)?.title),cell(edge.reason||edge.rule_id)
    ]),'Нет связей между узлами.')+'</details></div>';
}

function showNode(graph,id,control) {
  const node=graph.nodes.find(item=>item.id===id);
  if (!node) return;
  const relations=graph.edges.filter(edge=>edge.from===id||edge.to===id);
  $$('.node',detail).forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.action==='node:'+id)));
  const info=$('#node-info',detail);
  const path=control?.closest('.graph-path');
  if(path) path.after(info);
  info.innerHTML='<div class="stack"><h3>'+cell(node.kind==='fact'?eventLabel(node.title):node.title)+'</h3>'+
    (node.quote?'<blockquote>'+cell(node.quote)+'</blockquote>':'')+dl([
      ['Состояние',status(graphStates[node.state]||node.state,node.state==='validated'?'good':node.kind==='risk'?'bad':'')],
      ...[['Дата',node.date&&formatDate(node.date,true)],['Роль в событии',node.role&&cell(roles[node.role]||node.role)],['ИНН',node.inn&&cell(node.inn)],
        ['Сумма',node.amount!=null?amount(node.amount):null],['Достоверность',node.confidence==null?null:fmt(node.confidence*100)+'%'],
        ['Стадия',node.assertion&&cell(factLabels[node.assertion]||node.assertion)],
        ['Правило',node.rule_id&&cell(node.rule_id)],['Балл движка',node.score!=null?fmt(node.score):null],
        ['Основание',node.note&&cell(node.note)],['Источник',node.url&&link(node.url,node.source||'Первоисточник')]].filter(([,v])=>v)
    ])+(node.checks?'<details><summary>Результаты проверок</summary><pre>'+esc(JSON.stringify(node.checks,null,2))+'</pre></details>':'')+
    (relations.length?'<ul>'+relations.map(edge=>{
      const other=graph.nodes.find(n=>n.id===(edge.from===id?edge.to:edge.from));
      return '<li>'+cell(edge.label)+': '+textButton(other?.kind==='fact'?eventLabel(other.title):other?.title,'node:'+other?.id)+
        (edge.reason?' · '+cell(edge.reason):'')+'</li>';
    }).join('')+'</ul>':'')+'</div>';
}
function scoreBlock(d) {
  if (!d) return empty('Для компании пока нет расчёта скоринга.');
  return '<div class="section-body stack">'+kpis([
    ['Product Score',d.products.length?Math.max(...d.products.map(p=>p.score)):null,'Лучший продукт'],
    ['Risk Score',d.risks.length?d.risk_score:null,'Самый существенный риск'],
    ['Priority Score',d.priority_score,'Приоритет в скоринге']
  ])+'<p class="muted">Балл помогает упорядочить работу. Версия формулы '+cell(d.config_version)+'.</p>'+
    listTable(['Предложение или риск','Балл','Основание','Компоненты'],[...d.products,...d.risks].map(r=>[
      cell(r.trigger),fmt(r.score),cell(r.materiality_note),'<details><summary>Показать</summary><pre>'+esc(JSON.stringify(r.components,null,2))+'</pre></details>'
    ]))+'</div>';
}
async function dossier(inn, rec, keepNotice='') {
  companyRequest?.abort();
  companyRequest=new AbortController();
  const signal=companyRequest.signal;
  modal('Досье компании','<p class="empty">Загрузка досье…</p><p data-result role="status"></p>');
  try {
    const d=await api('company/'+encodeURIComponent(inn),rec?{product:rec.product}:null,{signal});
    if (signal.aborted) return;
    openCompany={inn,rec,data:d};
    const c=d.company;
    const firstId=d.graph.nodes.find(n=>n.id==='event:'+rec?.event_id)?.id||d.graph.nodes[0]?.id;
    const opportunities=d.recommendations.filter(row=>row.kind==='product');
    const risks=d.recommendations.filter(row=>row.kind==='risk');
    const chosen=rec || (opportunities[0]?{id:opportunities[0].id,product:opportunities[0].trigger}:risks[0]?{id:risks[0].id,product:risks[0].trigger}:null);
    modal(c.name||inn,'<div class="stack">'+
      dl([['ИНН','<span class="mono">'+cell(inn)+'</span>'],['ОГРН',cell(c.ogrn)],['Регион',cell(regionLabel(c.region))],['ОКВЭД',cell(c.okved)],
        ['МСП',c.is_msp?cell(c.msp_category||'В реестре МСП'):'В реестре МСП не отмечено'],['Проверено',formatDate(c.checked_at,true)]])+
      (rec?section('Что сделать дальше','<div class="section-body stack">'+status(bucketLabels[rec.contact_priority],tone(rec.contact_priority))+
        '<p>'+cell(rec.next_best_action)+'</p>'+dl([['Почему в этой очереди',cell(rec.urgency_reason)],['Срок из источника',formatDate(rec.action_due_at,true)],
          ['Правило срочности',cell(rec.rule_version)],['Следующая задача',formatDate(rec.follow_up,true)]])+'</div>'):'')+
      section('Как появилось предложение',graphBlock(d.graph,firstId))+
      section('Скоринг',scoreBlock(d.decision))+
      section('Продукты',listTable(['Продукт','Основание','Фактов'],opportunities.map(r=>[
        textButton(r.trigger,'open-rec:'+encodeURIComponent(r.id)),cell(r.action),fmt(r.event_count)]),'Подтверждённых продуктовых рекомендаций пока нет.'))+
      section('Риски',listTable(['Риск','Основание','Фактов'],risks.map(r=>[
        textButton(r.trigger,'open-rec:'+encodeURIComponent(r.id)),cell(r.action),fmt(r.event_count)]),'Активных риск-сигналов нет.'))+
      '<details><summary>История подтверждённых событий</summary>'+listTable(['Дата','Событие','Цитата','Первоисточник'],
        d.facts.map(f=>[formatDate(f.event_date,true),cell(eventLabel(f.event_type)),cell(f.quote),link(f.url)]))+'</details>'+
      '<details><summary>Публикации для проверки</summary>'+listTable(['Заголовок','Дата'],d.publications_to_check.map(n=>[
        link(n.url,n.title),formatDate(n.published_at,true)]),'Сохранённых упоминаний нет.')+'</details>'+
      section('Работа менеджера', '<div class="section-body stack">'+(chosen&&!d.read_only?button('Обновить задачу','edit-task','primary'):
        '<p class="muted">'+(d.read_only?'Сохранение задач доступно с токеном менеджера.':'Сначала нужна рекомендация для этой компании.')+'</p>')+
        listTable(['Рекомендация','Статус','Повторный контакт','Заметка'],d.tasks.map(t=>[cell(t.product),status(workLabels[t.state]),formatDate(t.follow_up,true),cell(t.note)]),
          'По компании ещё нет задач.')+
        (d.task_history.length?'<details><summary>История задач</summary>'+listTable(['Время','Действие'],d.task_history.map(t=>[
          formatDate(t.created_at),cell(workLabels[JSON.parse(t.after).state]||'Обновлена')]))+'</details>':'')+
        '<p data-result role="status" class="muted">'+cell(keepNotice||'')+'</p></div>')+'</div>');
    if(firstId) showNode(d.graph,firstId);
    bindActions(detail,async(action,control)=>{
      if(action.startsWith('node:')) return showNode(d.graph,action.slice(5),control);
      if(action==='edit-task') return taskForm(chosen);
      if(action.startsWith('open-rec:')) {
        const id=decodeURIComponent(action.slice(9));
        const other=d.recommendations.find(r=>r.id===id);
        const exact=(latest?.items||[]).find(r=>r.id===id);
        return dossier(inn,exact||{id:other.id,product:other.trigger});
      }
    });
  } catch(error) {
    if(!signal.aborted) modalStatus(error.message,true);
  }
}
function taskForm(rec) {
  const {inn,rec:prior,data:d}=openCompany;
  const item=d.tasks.find(task=>task.recommendation_id===rec.id);
  modal('Задача по рекомендации','<form id="task-form" class="stack"><p>'+cell(rec.product)+'</p><div class="form-grid">'+
    choices('Действие','state',Object.entries(workLabels).filter(([key])=>key!=='unassigned'),item?.state||'in_progress')+
    field('Повторный контакт','follow_up',item?.follow_up||'',{type:'date'})+
    '<label class="wide">Заметка<textarea name="note" aria-label="Заметка" maxlength="1200" placeholder="Для закрытия укажите причину">'+cell(item?.note||'')+'</textarea></label></div>'+
    '<div class="flow-actions"><button class="button primary" type="submit">Сохранить задачу</button>'+button('Вернуться к досье','back')+'</div>'+
    '<p role="status" class="muted" data-result></p></form>');
  bindActions(detail,()=>dossier(inn,prior));
  const form=$('#task-form',detail);
  form.onsubmit=async event=>{
    event.preventDefault();
    const submit=$('button[type="submit"]',form);
    if(submit.disabled) return;
    submit.disabled=true;
    try {
      await post('tasks',{...formData(form),recommendation_id:rec.id,version:item?.version||0});
      await refresh();
      await dossier(inn,prior,'Задача сохранена.');
    } catch (error) { modalStatus(error.message,true); }
    finally { submit.disabled=false; }
  };
}
async function action(action) {
  const [key,id,extra]=action.split(':');
  if (key==='refresh') return refresh();
  if (key==='page'||key==='bucket') {
    setControl(key,id);
    if(key==='bucket') setControl('page','');
    syncControls(); return refresh();
  }
  if(key==='remove') {
    controls.delete(id,decodeURIComponent(extra));setControl('page','');syncControls(); return refresh();
  }
  if (key==='company-row') {
    const row=latest.items[Number(id)];
    return dossier(row.inn,row);
  }
  if (key==='company') return dossier(id);
  if (key==='demo') {
    const d=await api('demo');
    modal('Учебный пример цепочки','<div class="stack"><p class="muted">Условный сценарий. Компания, документы и даты вымышлены.</p>'+
      '<h3>'+cell(d.name)+'</h3>'+section('Строительство цеха',graphBlock(d,d.nodes[0].id))+'</div>');
    showNode(d,d.nodes[0].id);
    bindActions(detail,(item,control)=>{ if(item.startsWith('node:')) showNode(d,item.slice(5),control); });
    return;
  }
  if (key==='hypothesis') {
    const h=latest.items[Number(id)];
    modal(h.actor||scenarioLabels[h.scenario]||h.scenario,'<div class="stack">'+
      status(hypothesisLabels[h.state]||h.state,h.state==='supported'?'good':'warn')+
      '<p>'+cell(h.next_action)+'</p>'+section('Публикации и факты',listTable(['Цитата','Издание','Стадия'],h.evidence.map(e=>[
        cell(e.quote),link(e.origin,e.source),cell(factLabels[e.stage]||e.stage)
      ]),'Подтверждений пока нет.'))+
      section('Что проверить',listTable(['Условие','Следующий срок'],h.verification.map(v=>[
        cell(reasons[v.predicate]||v.predicate),formatDate(v.next_at)
      ]),'Активных проверок пока нет.'))+(h.inn?button('Открыть досье','company:'+h.inn):'')+'</div>');
    bindActions(detail,action);
  }
}
