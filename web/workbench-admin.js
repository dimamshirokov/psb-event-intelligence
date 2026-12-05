import {
  $, $$, slug, panel, actions, detail, controls, esc, fmt, formatDate, link, empty, button, textButton,
  section, kpis, dl, status, listTable, pager, field, choices, multi, dates, formData, setControl,
  syncControls, notice, api, post, modal, closeModal, modalStatus, bindActions, bindFilters, filterButtons, load,
  noRisk, signed, kv, search, segments
} from './workbench.js';

const states = {draft:'Черновик',active:'Активен',paused:'Пауза',archived:'Архив',not_polled:'Без проверки',
  live_verified:'Доступен',degraded:'Сбой',blocked_credentials:'Нет доступа',blocked_plan:'Ограничение тарифа',
  blocked_access:'Доступ закрыт',disabled:'Отключён',configured:'Настроен',queued:'В очереди',running:'Выполняется',
  succeeded:'Завершён',failed:'Ошибка',cancelled:'Отменён',processed:'Обработан',new:'Новый',pending:'Ожидает',
  not_found:'ИНН не найден',mapped:'Привязан',validated:'Проверен',supported:'Подтверждена',
  needs_evidence:'Нужны доказательства',refuted:'Опровергнута',expired:'Истекла',closed:'Закрыта',open:'Открыта'};
const kinds={rss:'RSS / Atom',niche_html:'HTML',auto:'Авто',tavily:'Tavily',laws:'СОЗД',fns_debt:'Выгрузка ФНС',
  fns_support:'Реестр поддержки',fns_status:'Реестр ФНС',development_news:'Новости развития',zakupki:'ЕИС',
  tenderguru:'TenderGuru',sprosradar:'СпросРадар',company_news:'Новости компаний',demo:'Демо',hh:'HeadHunter'};
const steps={collector:'Сбор',parser:'Парсинг',mapper:'Поиск ИНН',validator:'Проверка',intelligence:'Гипотезы',
  rules:'Правила',ranker:'Ранжирование',verification:'Перепроверка'};
const purposes={sales:'Продажи',risk:'Риски',trends:'Тренды',verification:'Проверка'};
const goals={event_discovery:'Поиск событий',company_resolution:'Поиск юрлица',event_verification:'Проверка события',
  company_enrichment:'Данные о компании',industry_trend:'Отраслевой тренд'};
const actionsLabels={save:'Сохранение',test_failed:'Проверка с ошибкой',test_succeeded:'Источник проверен',
  test_empty:'Проверка без результатов',enqueue:'Запуск сбора',preview:'Тестовый поиск',task:'Обновление задачи'};
const sourceFields=['q','kind','niche','region','status','state','priority','sort','from','to'];
const pipelineFields=['q','stage','source','status','model','reason','from','to'];
const auditFields=['q','kind','actor','action','source','status','reason','from','to'];
const toOptions = map => Object.entries(map);
const cell = x => esc(x ?? '—');
const suffix = (x, unit) => x == null ? '—' : fmt(x)+' '+unit;
const stateMark = key => status(states[key]||key,({active:'good',live_verified:'good',succeeded:'good',supported:'good',running:'now',
  pending:'warn',queued:'warn',draft:'warn',needs_evidence:'warn',failed:'bad',degraded:'bad',blocked_access:'bad',
  blocked_plan:'bad',blocked_credentials:'bad',refuted:'bad'})[key]||'');
const attrs = x => (x || []).join(', ');
let data;
let snapshotCache;
let currentDialogId;

export function refresh(quiet=false) {
  actions.innerHTML=button('Обновить','refresh')+(
    slug==='sources'?button('Выгрузить CSV','csv')+button('Добавить источник','add-source','primary'):
    slug==='strategies'?button('Добавить стратегию','add-strategy','primary'):'');
  bindActions(actions,doAction);
  return load(async signal=>{
    const route = {overview:'snapshot',pipeline:'pipeline'}[slug] || slug;
    const payload = await api(route,controls,{signal});
    if (slug==='pipeline') {
      const current=new URLSearchParams(controls);
      current.delete('stage');
      snapshotCache=await api('snapshot',current,{signal});
    }
    if (signal.aborted) return;
    data=payload;
    render();
  },quiet);
}
function render() {
  panel.innerHTML=({overview,sources,strategies,pipeline,signals,metrics,rules,audit})[slug](data);
  bindActions(panel,doAction);
  const fields={
    overview:['from','to','source','event_type'],sources:sourceFields.filter(key=>key!=='sort'),pipeline:pipelineFields,
    signals:['state','region','inn','event_type','source','from','to'],metrics:['from','to','source'],audit:auditFields
  }[slug];
  if (fields) bindFilters($('#filters',panel),fields,refresh);
}
const selectScope=(options={})=>choices('Источник','source',[['','Все'],...(options.sources||[]).map(x=>[x,x])],controls.get('source')||'');
function losses(payload,level) {
  return listTable(['Причина','Этап','Записей'],(payload||[]).filter(row=>!['doc_signal','signal'].includes(row.reason)).sort((a,b)=>b.count-a.count).map(row=>[
    textButton(row.label,'loss:'+level+':'+row.reason),cell(row.stage_label),fmt(row.count)
  ]),'В выбранном срезе нет причин потерь.');
}
function stageRail(stages,selected) {
  return '<div class="rail">'+Object.entries(stages).map(([name,value])=>'<button type="button" data-action="stage:'+name+
    '" '+(selected===name?'aria-pressed="true"':'aria-pressed="false"')+'>'+esc(steps[name])+'<strong>'+fmt(value.n)+'</strong><small>'+
    (name==='collector'?'Документы':value.age_seconds==null?'Очередь пуста':'Старейшая: '+fmt(Math.round(value.age_seconds/60))+' мин')+'</small></button>').join('')+'</div>';
}
function overview(d) {
  const relevant=d.sources.filter(row=>row.state==='active');
  const yes=relevant.filter(row=>row.status==='live_verified');
  const bad=relevant.filter(row=>['blocked_access','blocked_credentials','blocked_plan','degraded'].includes(row.status));
  const scheduler = d.scheduler.heartbeat ? (Date.now()/1000-d.scheduler.heartbeat < 90?'Работает':'Нет свежих отметок') : 'Нет отметки';
  const date=d.stages.collector.last_at;
  const queued=Object.entries(d.stages).filter(([k])=>k!=='collector').reduce((n,[,v])=>n+v.n,0);
  const lastSuccess = Math.max(0,...d.sources.map(row=>row.last_success||0));
  const failed = d.sources.filter(row=>row.error);
  const summary = kpis([
    ['Планировщик',scheduler,d.scheduler.heartbeat ? formatDate(d.scheduler.heartbeat):'По отметке движка'],
    ['База данных','Доступна',date?'Последний сбор '+formatDate(date):'Документов пока нет'],
    ['LLM / поиск',d.llm_configured?'LLM подключена':'Разбор правилами',d.tavily_configured?(states[d.tavily_status]||'Tavily настроен'):'Tavily без ключа'],
    ['Источники',relevant.length,'Доступны '+yes.length+' · блокеры '+bad.length],
    ['Записи в очередях',queued,'Все этапы после сбора'],
  ]);
  const measures = kpis([
    ['Документы в срезе',d.stages.collector.n,'По дате публикации'],
    ['Продуктовые пары',d.recommendations.product||0,'Активные ИНН + продукт · вся база'],
    ['Риск-сигналы',d.recommendations.risk||0,'Активные ИНН + вид риска · вся база'],
    ['Гипотезы',d.hypotheses.reduce((sum,row)=>sum+row.n,0),'Все состояния · вся база']
  ]);
  const funnel=(title,code)=>{
    const labels={facts:'Извлечено фактов',identified:'Есть ИНН',eligible:'Компания в МСП',validated:'Проверено',matched:'Есть триггер',active:'С активным триггером',unresolved:'Без сопоставления'};
    const values=d.funnel[code].events;
    return section(title,listTable(['Этап','Уникальных событий'],Object.entries(labels).map(([key,label])=>
      [textButton(label,'funnel:'+code+':'+key),fmt(values[key])]))+'<div class="section-body"><small>Самостоятельные счётчики фактов · '+formatDate(d.as_of)+' МСК</small></div>');
  };
  return '<div class="stack">'+summary+
    '<form class="filters" id="filters">'+selectScope(d.options)+choices('Событие','event_type',[['','Все'],...d.options.event_types.map(e=>[e.type,e.label])],controls.get('event_type')||'')+dates()+filterButtons+'</form>'+
    measures+section('Очереди',stageRail(d.stages),'<small>Последний успешный опрос: '+formatDate(lastSuccess)+'</small>')+
    '<div class="grid2">'+funnel('Продуктовые события','product')+funnel('Рисковые события','risk')+'</div>'+
    '<div class="grid2">'+section('Потери: документы',losses(d.diagnostics.document.reasons,'document'))+
    section('Потери: события',losses(d.diagnostics.event.reasons,'event'))+'</div>'+
    '<div class="grid2">'+section('Выход источников',listTable(['Источник','Пар на 100','Документы'],
      [...d.sources].filter(r=>r.yield_per_100_docs!=null && r.source_kind!=='structured').sort((a,b)=>b.yield_per_100_docs-a.yield_per_100_docs).slice(0,6)
      .map(r=>[textButton(r.label,'source:'+r.name),fmt(r.yield_per_100_docs),fmt(r.documents)])))+
    section('Сбои доступа',listTable(['Источник','Состояние','Причина'],failed.slice(0,6).map(r=>[textButton(r.label,'source:'+r.name),stateMark(r.status),cell(r.error)]),
      'Ошибок в последнем зарегистрированном опросе нет.'))+'</div>'+
    section('Реестр МСП','<div class="section-body">'+dl([['Последняя загрузка',esc(d.msp.loaded_at||d.msp.imported_at||'Дата импорта не записана')],
      ['Записей при импорте',fmt(d.msp.rows_imported)]])+'</div>')+'</div>';
}
function sources(d) {
  const f=d.facets;
  const sort=[['','Название'],['yield_per_100_docs','Выход'],['failures','Ошибки'],['last_success','Синхронизация'],
    ['documents','Объём'],['latency_ms','Задержка'],['priority','Приоритет']];
  return '<div class="stack"><div class="bar-row"><span></span>'+segments(sort,controls.get('sort')||'','sort')+'</div><form id="filters" class="filters">'+
    search('q','Поиск по названию или домену…','Источник')+
    multi('Тип','kind',f.kind.map(key=>[key,kinds[key]||key]))+multi('Ниша','niche',f.niche)+multi('Регион','region',f.region)+
    multi('Доступ','status',f.status.map(key=>[key,states[key]||key]))+multi('Активность','state',f.state.map(key=>[key,states[key]||key]))+
    multi('Приоритет','priority',f.priority)+dates()+filterButtons+'</form>'+
    section('Источники',listTable(['Источник','Тип и охват','Состояние','Синхронизация','Документы','Факты / проверено','Пар на 100','Ошибки'],d.items.map(r=>[
      textButton(r.label,'source:'+r.name)+(!r.url?'':'<small class="break">'+cell(new URL(r.url).hostname)+'</small>'),
      cell(kinds[r.kind]||r.kind)+'<small>'+cell(r.niche||r.region||'Охват не задан')+'</small>',
      stateMark(r.state)+'<small>'+stateMark(r.status)+'</small>',
      formatDate(r.last_success)+'<small>Далее: '+(r.state==='active'?formatDate(r.next_at):'пауза')+'</small>',
      fmt(r.documents)+'<small>Полный текст: '+fmt(r.fulltext_documents)+'</small>',
      fmt(r.events)+' / '+fmt(r.verified_events),fmt(r.yield_per_100_docs),fmt(r.failures)
    ]))+pager(d),'<small>Знаменатель — обработанные документы</small>')+'</div>';
}
function sourceForm(cfg={}) {
  const old=Boolean(cfg.name);
  const registered=old&&!cfg.managed;
  modal(old?'Настройки источника':'Добавить источник','<form id="source-form" class="stack">'+
    '<fieldset data-step="1"><legend>1. Источник</legend><div class="form-grid">'+
    field('Название','label',cfg.label||'',{required:true})+field('Код','name',cfg.name||'',{required:true,readonly:old,placeholder:'industry_press'})+
    (registered?field('Адаптер','kind',cfg.kind,{readonly:true}):choices('Тип','kind',[['auto','Определить автоматически'],['rss','RSS / Atom'],['niche_html','HTML со списком новостей']],cfg.kind||'auto'))+
    (registered?field('URL','url',cfg.url||'',{readonly:true}):field('URL публичного списка или ленты','url',cfg.url||'',{type:'url',required:true,placeholder:'https://example.ru/rss.xml'}))+
    (!registered?field('Разрешённые домены через запятую','domains',attrs(cfg.domains),{placeholder:'По умолчанию домен URL',wide:true})+
      field('Префикс пути к статьям для HTML','path_prefix',cfg.path_prefix||'/',{placeholder:'/news/',wide:true}):'')+
    field('Ниша','niche',cfg.niche||'')+field('Регион','region',cfg.region||'')+choices('Назначение','purpose',toOptions(purposes),cfg.purpose||'sales')+
    field('Коды событий через запятую','expected_events',attrs(cfg.expected_events))+
    '</div></fieldset><fieldset data-step="2"><legend>2. Сбор и расписание</legend><div class="form-grid">'+
    field('Интервал, секунды','interval_seconds',cfg.interval_seconds||1800,{type:'number',required:true})+
    field('Приоритет от 1 до 100','priority',cfg.priority||50,{type:'number',required:true})+
    (!registered?field('Дней с публикации','window_days',cfg.window_days||30,{type:'number',required:true})+
      field('Документов за сбор','per_poll',cfg.per_poll||5,{type:'number',required:true}):'')+
    '</div></fieldset><fieldset data-step="3"><legend>3. Проверка и сохранение</legend><div class="stack">'+
    '<p class="muted">'+(registered&&!['rss','niche_html'].includes(cfg.kind)?'Этот адаптер проверяется отдельным запуском сбора.':
      'Проверка читает до пяти публикаций. Документы и сигналы в конвейер пока не поступают.')+'</p>'+
    '<div class="flow-actions">'+(registered&&!['rss','niche_html'].includes(cfg.kind)?'':button('Проверить источник','test-source'))+
    button('Сохранить '+(old&&cfg.state!=='draft'?'настройки':'черновик'),'draft-source')+button('Сохранить и активировать','activate-source','primary')+'</div>'+
    '<p data-result role="status" class="muted"></p><div id="preview"></div></div></fieldset></form>');
  const form=$('#source-form',detail);
  form.onsubmit=event=>event.preventDefault();
  bindActions(detail,async(action,control)=>{
    if (!form.reportValidity()) return;
    const fields=formData(form);
    if (!fields.domains) delete fields.domains;
    const body={...fields,version:cfg.version||0};
    control.disabled=true;
    try {
      if (action==='test-source') {
        modalStatus('Читаем публикации…');
        const preview=await post('sources/test',body);
        const info=preview.verified?'Источник проверен. Настройки можно активировать.':'Нет образца с датой публикации и текстом.';
        modalStatus(info,!preview.verified);
        $('#preview',detail).innerHTML='<small>'+cell(kinds[preview.adapter]||preview.adapter)+' · HTTP '+fmt(preview.http_status)+' · '+fmt(preview.latency_ms)+' мс</small>'+
          listTable(['Публикация','Дата','Извлечённый текст'],preview.samples.map(item=>[
            link(item.url,item.title)+(item.duplicate?'<small>Уже в базе</small>':''),formatDate(item.published_at,true),cell(item.text||'Текст не извлечён')
          ]),'Публикаций для проверки нет.');
      } else {
        const keep=old&&cfg.state!=='draft'?cfg.state:'draft';
        const result=await post('sources/save',{...body,state:action==='activate-source'?'active':keep});
        closeModal();
        await refresh();
        notice(result.state==='active'?'Источник сохранён и включён в расписание.':'Настройки источника сохранены.');
      }
    } finally { control.disabled=false; }
  });
}
async function sourceDetail(id) {
  currentDialogId=id;
  const row=await api('sources/'+encodeURIComponent(id));
  if (currentDialogId!==id) return;
  const r=row.config;
  const sync=row.state==='active'?button('Запустить сбор','run-source','primary')+button('Поставить на паузу','pause-source'):
    row.state==='paused'?button('Возобновить','resume-source','primary'):'';
  modal(row.label,'<div class="stack">'+dl([
    ['Состояние',stateMark(row.state)+' · '+stateMark(row.status)],['Адаптер',cell(kinds[row.kind]||row.kind)],['Адрес',link(row.url,row.url)],
    ['Охват',cell([row.niche,row.region].filter(Boolean).join(' · ')||'Не задан')],['События',cell(attrs(row.expected_events)||'Не заданы')],
    ['Расписание',suffix(row.interval_seconds,'с')+' · приоритет '+fmt(row.priority)],['Следующий запуск',row.state==='active'?(row.next_at?formatDate(row.next_at):'После запуска Scheduler'):'Пауза'],
    ['Последний сбор',formatDate(row.last_success)+' · '+suffix(row.latency_ms,'мс')],['Последний сбой',cell(row.error)],
    ['Документы за сбор',fmt(row.last_received)+' · дубликатов '+fmt(row.last_duplicates)],
    ['Метрики',fmt(row.verified_events)+' проверено · '+fmt(row.verified_inn_products)+' пар · '+fmt(row.risks)+' видов риска'],
    ['Полный текст',fmt(row.fulltext_documents)+' документов · '+fmt(row.observed_scope)+' с отметкой объёма'],
    ['Расход',fmt(row.cost.llm_calls)+' вызовов LLM · '+fmt(row.cost.search_credits)+' кредитов поиска'],
    ['Версия',fmt(row.version)]
  ])+'<div class="flow-actions">'+sync+button('Изменить настройки','edit-source')+button('Обновить состояние','reload-source')+
  (row.state!=='archived'?button('Архивировать','archive-source','subtle'):'')+'</div><p data-result role="status" class="muted"></p>'+
    section('Последние сборы',listTable(['Дата','Результат','Получено','Добавлено','Задержка','Ошибка'],(row.history||[]).map(h=>[
      formatDate(h.at),stateMark(h.state),fmt(h.received),fmt(h.new_documents),suffix(h.latency_ms,'мс'),cell(h.error)
    ]),'История появится после первого сбора.'))+
    section('Ручные запуски',listTable(['Задача','Статус','Создана','Новые','Причина'],row.jobs.map(j=>[
      '<span class="mono" title="'+esc(j.id)+'">'+esc(j.id.slice(0,8))+'</span>',stateMark(j.state),formatDate(j.created_at),fmt(j.received),cell(j.error)
    ]),'Ручных запусков пока нет.'))+
    section('Документы',listTable(['Публикация','Дата'],row.documents.map(doc=>[link(doc.url,doc.title),formatDate(doc.published_at,true)]),'Документы ещё не собраны.'))+
    '<details><summary>История настроек и проверок</summary>'+listTable(['Действие','Дата','Результат'],row.audit.map(a=>[
      cell(actionsLabels[a.action]||a.action),formatDate(a.created_at),'<details><summary>'+esc(Object.keys(a.after??{}).length+' полей')+'</summary>'+kv(a.after)+'</details>'
    ]),'Изменений настроек пока нет.')+'</details></div>');
  bindActions(detail,async(action,control)=>{
    if(action==='edit-source') return sourceForm(r);
    if(action==='reload-source') return sourceDetail(id);
    control.disabled=true;
    try {
      if(action==='run-source') {
        const job=await post('sources/run',{name:id});
        await sourceDetail(id);
        modalStatus('Сбор '+job.id.slice(0,8)+': '+(states[job.state]||job.state)+'.');
        return;
      }
      const state={ 'pause-source':'paused','resume-source':'active','archive-source':'archived' }[action];
      if(state==='archived' && !confirm('Архивировать источник? Документы и история сохранятся.')) return;
      await post('sources/save',{...r,state});
      await refresh();
      return sourceDetail(id);
    } finally { control.disabled=false; }
  });
}
function strategies(d) {
  return '<div class="stack">'+section('Tavily', '<div class="section-body">'+dl([
    ['Подключение',d.configured?stateMark(d.status.status||'configured'):'Задайте TAVILY_API_KEY на сервере'],
    ['Сбор по расписанию',d.source_state==='active'?'Включён':'<a class="detail-link" href="/admin/sources?q=tavily">Включить источник Tavily ↗</a>'],
    ['Запросы',fmt(d.status.requests)+' · '+cell(d.status.day)],['Последний результат',cell(d.status.error||'—')]
  ])+'</div>')+section('Профили поиска',listTable(['Стратегия','Цель','Домены','Квота / сегодня','Следующий поиск','Статус'],
    d.items.map(row=>[textButton(row.label,'strategy:'+row.name),cell(goals[row.goal]),cell(attrs(row.include_domains)),
      fmt(row.quota)+' / '+fmt(row.usage.requests),formatDate(row.usage.next_at),stateMark(row.state)]),'Пользовательских стратегий пока нет.'))+
    section('Базовые запросы',listTable(['Задача','Запрос','Домены'],d.defaults.map(r=>[cell(r.kind),cell(r.query),cell(attrs(r.domains))]),'Базовых запросов нет.'))+'</div>';
}
function strategyForm(cfg={}) {
  const old=Boolean(cfg.name);
  modal(old?'Поисковая стратегия':'Добавить стратегию','<form id="strategy-form" class="stack"><div class="form-grid">'+
    field('Название','label',cfg.label||'',{required:true})+field('Код','name',cfg.name||'',{required:true,readonly:old})+
    choices('Цель','goal',toOptions(goals),cfg.goal||'event_discovery')+
    field('Поисковый запрос','query',cfg.query||'',{required:true,wide:true,placeholder:'{company} новый контракт в {region}'})+
    field('Компания для {company}','company',cfg.parameters?.company||'')+field('Регион для {region}','parameter_region',cfg.parameters?.region||'')+
    field('Событие для {event}','event',cfg.parameters?.event||'')+field('Проект для {project}','project',cfg.parameters?.project||'')+
    field('Разрешённые домены через запятую','domains',attrs(cfg.domains),{required:true})+field('Исключённые домены','exclude_domains',attrs(cfg.exclude_domains))+
    field('Ниша','niche',cfg.niche||'')+field('Регион профиля','region',cfg.region||'')+
    field('Коды событий','expected_events',attrs(cfg.expected_events))+field('Продукты','products',attrs(cfg.products))+
    field('Дней с публикации','window_days',cfg.window_days||30,{type:'number',required:true})+
    field('Интервал, секунды','interval_seconds',cfg.interval_seconds||3600,{type:'number',required:true})+
    field('Запросов в день','quota',cfg.quota||1,{type:'number',required:true})+
    field('Попыток в день','max_attempts',cfg.max_attempts||2,{type:'number',required:true})+
    field('Результатов за запрос','result_limit',cfg.result_limit||5,{type:'number',required:true})+'</div>'+
    '<div class="flow-actions">'+button('Сформировать запрос','render-query')+button('Выполнить тестовый поиск','preview-strategy')+
    button(old?'Сохранить настройки':'Сохранить черновик','draft-strategy')+
    (cfg.state==='active'?button('Поставить на паузу','pause-strategy'):button('Активировать','activate-strategy','primary'))+
    (old&&cfg.state!=='archived'?button('Архивировать','archive-strategy','subtle'):'')+
    '</div><p data-result role="status" class="muted"></p><div id="preview"></div>'+
    (cfg.usage?.history?.length?section('Последние обращения',listTable(['Время','Запрос','Кредиты','Ошибка'],
      cfg.usage.history.map(r=>[formatDate(r.at),r.requested?'Отправлен':'Из кеша',fmt(r.credits),cell(r.error)]))):'')+'</form>');
  const form=$('#strategy-form',detail);
  form.onsubmit=event=>event.preventDefault();
  bindActions(detail, async(action,control)=>{
    if (!form.reportValidity()) return;
    const fields=formData(form);
    const body={...fields,version:cfg.version||0,parameters:{company:fields.company,region:fields.parameter_region,event:fields.event,project:fields.project}};
    control.disabled=true;
    try {
      if (action==='render-query') {
        return modalStatus(fields.query.replace(/\{(company|region|event|project)\}/g,(_,key)=>body.parameters[key]||'{'+key+'}'));
      }
      if (action==='preview-strategy') {
        modalStatus('Отправляем один запрос в Tavily…');
        const preview=await post('strategies/preview',body);
        modalStatus(preview.query+' · кредиты: '+fmt(preview.credits));
        return $('#preview',detail).innerHTML=listTable(['Кандидат в первоисточники','Фрагмент'],preview.samples.map(x=>[
          link(x.url,x.title||x.url),cell(x.text)
        ]),'Публикаций на разрешённых доменах не найдено.');
      }
      if (action==='archive-strategy'&&!confirm('Архивировать стратегию? История поиска сохранится.')) return;
      const state={'activate-strategy':'active','pause-strategy':'paused','archive-strategy':'archived'}[action]||cfg.state||'draft';
      await post('strategies/save',{...body,state});
      closeModal();
      await refresh();
      notice('Стратегия сохранена.');
    } finally { control.disabled=false; }
  });
}
function pipeline(d) {
  const overviewData=snapshotCache;
  const stage=controls.get('stage')||'collector';
  return '<div class="stack">'+section('Этапы',stageRail(overviewData.stages,stage),
    '<small>Лимит одновременно работающих сборщиков: '+fmt(overviewData.workers)+'</small>')+
    '<form class="filters" id="filters">'+search('q','Поиск по записи или ИНН…','Запись или ИНН')+
    choices('Этап','stage',toOptions(steps),stage)+selectScope(overviewData.options)+field('Статус','status',controls.get('status')||'')+
    field('Модель','model',controls.get('model')||'')+field('Причина','reason',controls.get('reason')||'')+dates()+filterButtons+'</form>'+
    section('Записи',listTable(['Запись','Источник','Статус','Время','Попытки / повтор','Задержка','Модель','Причина'],
      d.items.map(row=>[
        stage==='collector'?textButton(row.id.slice(0,8),'source:'+row.source):
          stage==='verification'?cell(row.id):textButton(row.id.slice(0,12),'record:'+(stage==='parser'?'document':'event')+':'+row.id),
        cell(row.source),stateMark(row.status),formatDate(row.at),fmt(row.attempts)+' / '+formatDate(row.next_retry),
        suffix(row.latency_ms,'мс'),cell(row.model),cell(row.reason||'—')
      ]),'В этом срезе нет задач этапа.')+pager(d))+
    section('Задержки за 24 ч',listTable(['Этап','Последняя обработка','p50','p95','Ошибки'],
      Object.entries(overviewData.stages).map(([name,value])=>[
        cell(steps[name]),formatDate(value.last_run),suffix(value.p50,'мс'),suffix(value.p95,'мс'),fmt(value.errors)
      ])))+
    section('Типы документов',listTable(['Тип документа','Статус','Документы'],
      overviewData.documents.map(row=>[cell(row.source_type),stateMark(row.status),fmt(row.n)])))+'</div>';
}
function signals(d) {
  return '<div class="stack"><form class="filters" id="filters">'+
    choices('Гипотеза','state',[['','Все'],...['supported','needs_evidence','refuted','closed','expired','open'].map(key=>[key,states[key]])],controls.get('state')||'')+
    field('ИНН','inn',controls.get('inn')||'')+field('Регион','region',controls.get('region')||'')+
    field('Источник','source',controls.get('source')||'')+field('Код события','event_type',controls.get('event_type')||'')+dates()+filterButtons+'</form>'+
    section('Гипотезы',listTable(['Компания / проект','Сценарий','Регион','Состояние','Следующая проверка','Основания'],
      d.items.map(h=>[textButton(h.actor||h.inn||h.project_id||h.id,'signal:'+h.id),
        cell(h.scenario),cell(h.region),stateMark(h.state),formatDate(h.verification.find(v=>v.next_at)?.next_at),fmt(h.evidence.length)]
      ),'Гипотез в этом срезе нет.')+pager(d))+
    section('Тренды',listTable(['Тема','Регион','Дата','Разбор'],
      d.trends.map((t,index)=>[cell(t.topic),cell(t.region),formatDate(t.as_of,true),textButton('Показатели','trend:'+index)]),
      'Нет измеренных рядов для показа.'))+'</div>';
}
function metrics(d) {
  const formatPct=(a,b)=>b?fmt(100*a/b)+'%':'—';
  const active=d.sources.filter(row=>row.state==='active');
  const expected=active.filter(row=>!['not_polled','configured','disabled'].includes(row.status));
  const measured=active.filter(row=>row.status==='live_verified').length;
  const content=d.sources.filter(row=>row.observed_scope);
  const supported=d.hypotheses.find(row=>row.state==='supported')?.n||0;
  const resolved=d.hypotheses.filter(row=>['supported','refuted','closed','expired'].includes(row.state)).reduce((acc,r)=>acc+r.n,0);
  const maximum=Math.max(1,...d.by_day.map(day=>Math.max(day.fetched,day.processed)));
  const graph=d.by_day.length?d.by_day.slice(-32).map(day=>'<div class="trend-row"><small>'+formatDate(day.day,true)+'</small><div class="bars" aria-hidden="true">'+
    '<span style="width:'+(100*day.fetched/maximum)+'%"></span><span style="width:'+(100*day.processed/maximum)+'%"></span></div>'+
    '<small>'+fmt(day.fetched)+' / '+fmt(day.processed)+'</small></div>').join(''):empty('Нет обработанных записей в выбранной дате.');
  return '<div class="stack"><form id="filters" class="filters">'+field('Источник','source',controls.get('source')||'')+dates()+filterButtons+'</form>'+
    kpis([['Доступность',formatPct(measured,expected.length),'Последний опрос · '+expected.length+' измеренных'],['Полный текст',
      formatPct(content.reduce((a,r)=>a+(r.fulltext_documents||0),0),content.reduce((a,r)=>a+r.observed_scope,0)),'Среди записей с отметкой объёма'],
      ['Подтверждённые гипотезы',formatPct(supported,resolved),'Из '+resolved+' закрытых или подтверждённых · вся база'],
      ['События с ИНН',formatPct(d.mapping?.identified,d.mapping?.n),'Фактов в периоде: '+fmt(d.mapping?.n)],
      ['Запросы Tavily',d.tavily.requests,cell(d.tavily.day)]])+
    section('Поступило и обработано','<div class="section-body">'+graph+'</div>','<span class="legend-inline"><span><i style="background:var(--ink-3)"></i>поступило</span><span><i style="background:var(--green)"></i>обработано</span><span>'+cell(d.from)+' — '+cell(d.to)+' UTC</span></span>')+
    section('Задержка',listTable(['Измерение','p50','p95','Записей','Единица'],Object.entries(d.latencies).map(([k,v])=>[
      cell(d.definitions[k][0]),fmt(v.p50),fmt(v.p95),fmt(v.n),cell(d.definitions[k][2]) ])))+
    section('Выход по источникам',listTable(['Источник','Вход','Документы','Пары','Пар на 100','Полный текст'],
      d.sources.filter(r=>r.documents).sort((a,b)=>b.documents-a.documents).map(r=>[
        textButton(r.label,'source:'+r.name),r.source_kind==='structured'?'Реестр / API':'Текст',fmt(r.documents),fmt(r.verified_inn_products),
        fmt(r.yield_per_100_docs),fmt(r.fulltext_documents)
      ])))+
    section('Использование LLM',listTable(['Провайдер','Задача','Исход','Записей','Попытки','Входные / выходные токены'],d.llm.map(r=>[
      cell(r.provider),cell(r.task),cell(r.outcome),fmt(r.n),fmt(r.attempts),fmt(r.prompt_tokens)+' / '+fmt(r.completion_tokens)
    ]),'Нет записей о вызовах LLM в этом периоде.'))+
    section('Словарь метрик',listTable(['Метрика','Как считается','Единица','Источник','Ограничение'],
      Object.values(d.definitions).map(r=>r.map(cell))))+'</div>';
}
function rules(d) {
  return '<div class="stack">'+section('Версии настроек',listTable(['Компонент','Версия'],Object.entries(d.versions).filter(([,v])=>typeof v==='string').map(r=>r.map(cell))))+
    section('Фильтры сбора','<div class="section-body stack"><p>Базовое окно публикаций — '+fmt(d.source_window_days)+' дней. У источников могут быть собственные окна.</p>'+
      '<p class="muted">Настройки движка доступны для чтения. Настройки отдельных источников и поисковых профилей меняются в их разделах.</p>'+
      Object.entries(d.reference).map(([file,body])=>'<details><summary>'+esc(file)+'</summary><pre>'+esc(body)+'</pre></details>').join('')+'</div>')+
    section('Проверка правил','<div class="section-body stack"><p class="muted">Сравните файл rules.yaml с текущей версией на последних подтверждённых событиях.</p>'+
      '<label>Файл правил<input id="candidate-yaml" type="file" accept=".yaml,.yml,text/yaml"></label>'+
      '<div>'+button('Сравнить на выборке','rule-preview','primary')+'</div></div>')+
    section('Скоринг', '<div class="section-body stack"><p>'+esc(d.scoring.note)+'</p><details><summary>Коэффициенты</summary>'+
      kv(d.scoring.values)+'</details></div>')+
    section('Справочник событий',listTable(['Название','Код','Тип'],d.events.map(e=>[cell(e.label),'<span class="mono">'+cell(e.type)+'</span>',e.risk?status('Риск','bad'):status('Событие')])))+'</div>';
}
function audit(d) {
  return '<div class="stack"><form class="filters" id="filters">'+search('q','Поиск по записи или ИНН…','Запись или ИНН')+
    choices('Изменения','kind',[['','Все'],['source','Источники'],['strategy','Стратегии'],['recommendation','Задачи']],controls.get('kind')||'')+
    field('Роль','actor',controls.get('actor')||'')+field('Действие','action',controls.get('action')||'')+
    field('Источник','source',controls.get('source')||'')+field('Статус','status',controls.get('status')||'')+
    field('Причина','reason',controls.get('reason')||'')+dates()+filterButtons+'</form>'+
    section('Изменения',listTable(['Время','Роль','Действие','Объект','Версии'],d.items.map(r=>[
      formatDate(r.created_at),cell(r.actor),cell(actionsLabels[r.action]||r.action),cell(r.entity_id),textButton('До и после','audit:'+r.id)
    ]),'Изменений в этом срезе нет.')+pager({...d,total:Math.max(d.total,d.decisions_total||0)}))+
    section('Решения',listTable(['Запись','ИНН','Событие','Источник','Статус','Причина','Дата'],d.decisions.map(r=>[
      textButton(r.id.slice(0,12),'record:event:'+r.id),cell(r.inn),cell(r.event_type),cell(r.source),stateMark(r.status),cell(r.reason_code),formatDate(r.updated_at)
    ])))+
    section('История гипотез',listTable(['Гипотеза','Состояние','Возможность','Дата'],d.hypotheses.map(r=>[
      cell(r.hypothesis_id),stateMark(r.state),cell(r.opportunity),formatDate(r.recorded_at)
    ]),'В этом срезе нет изменений гипотез.'))+'</div>';
}
function reality(d) {
  const item=d.document || d.event || d;
  return '<div class="stack">'+dl([
    ['Запись','<span class="mono">'+cell(item.id)+'</span>'],['Заголовок',cell(item.title)],['Компания',cell(item.company_name)],
    ['ИНН',cell(item.inn)],['Дата',formatDate(item.event_date||item.published_at,true)],['Источник',link(item.url,item.source)],
    ['Статус',stateMark(item.status)],['Причина',cell(d.explanation||d.reason_label||item.reason_code||d.reason)],
    ['Кто участвовал',cell(item.role)]
  ])+(item.quote&&!/^\s*</.test(item.quote)?'<blockquote>'+cell(item.quote)+'</blockquote>':'')+'</div>';
}
async function inspectRecord(level,id) {
  modal('Запись конвейера','<p class="empty">Загрузка записи…</p><p data-result role="status"></p>');
  try { const row=await api('diagnostics',{id,level}); modal('Запись конвейера',reality(row)); }
  catch(error) { modalStatus(error.message,true); }
}
async function inspectedList(route, level, title, payload, page=1) {
  modal(title,'<p class="empty">Загрузка списка…</p><p data-result role="status"></p>');
  const params=new URLSearchParams(controls);
  Object.entries({...payload,page}).forEach(([key,value])=>params.set(key,value));
  try {
    const d=await api(route,params);
    modal(title,listTable(['Запись','Дата','Источник','ИНН','Статус'],d.items.map(row=>[
      textButton(row.title||row.id,'record:'+level+':'+row.id),formatDate(row.event_date||row.published_at,true),
      cell(row.source),cell(row.inn),stateMark(row.status)
    ]))+pager(d)+'<p data-result role="status"></p>');
    bindActions(detail,async action=>{
      const [type,kind,id]=action.split(':');
      if(type==='page') return inspectedList(route,level,title,payload,Number(kind));
      if(type==='record') return inspectRecord(kind,id);
    });
  } catch(error) { modalStatus(error.message,true); }
}
async function doAction(action) {
  const [key,id,extra]=action.split(':');
  if (key==='refresh') return refresh();
  if (key==='page'||key==='sort') {
    setControl(key,id); if(key==='sort') setControl('page',''); syncControls(); return refresh();
  }
  if (key==='csv') {
    const blob=await api('sources.csv',controls,{csv:true});
    const href=URL.createObjectURL(blob);
    const anchor=document.createElement('a');
    anchor.href=href; anchor.download='psb-sources.csv'; anchor.click();
    setTimeout(()=>URL.revokeObjectURL(href),300);
    return;
  }
  if (key==='add-source') return sourceForm();
  if (key==='source') return sourceDetail(id);
  if (key==='add-strategy') return strategyForm();
  if (key==='strategy') return strategyForm(data.items.find(x=>x.name===id));
  if (key==='rule-preview') {
    const file=$('#candidate-yaml',panel).files[0];
    if(!file) return notice('Выберите файл rules.yaml.',true);
    if(file.size>32768) return notice('Файл должен быть меньше 32 КБ.',true);
    const result=await post('rules/validate',{yaml:await file.text(),limit:25});
    return modal('Проверка правил','<div class="stack">'+dl([
      ['Версия',cell(result.version)],['Проверено',fmt(result.sample)],['Изменили результат',fmt(result.affected)]
    ])+listTable(['Событие','ИНН','Было','Стало'],result.items.map(r=>[
      cell(r.event_type),cell(r.inn),cell(attrs(r.before)),cell(attrs(r.after))
    ]),'В этой выборке результат не изменился.')+'</div>');
  }
  if (key==='stage') {
    if (slug==='overview') {
      const q = new URLSearchParams(controls);
      q.set('stage',id);
      location.href='/admin/pipeline?'+q;
      return;
    }
    setControl('stage',id);setControl('page','');syncControls(); return refresh();
  }
  if (key==='record') return inspectRecord(id,extra);
  if (key==='loss') return inspectedList('diagnostics',id,'Причина потери или ожидания',{reason:extra,level:id});
  if (key==='funnel') return inspectedList('funnel','event',id==='risk'?'Рисковые события':'Продуктовые события',{kind:id,step:extra});
  if (key==='signal') {
    const h=data.items.find(x=>x.id===id);
    return modal(h.actor||h.scenario,'<div class="stack">'+dl([
      ['Состояние',stateMark(h.state)],['Проект / ИНН',cell(h.project_id||h.inn)],['Решение',cell(h.next_action)]
    ])+section('Доказательства',listTable(['Источник','Цитата','Стадия'],h.evidence.map(e=>[
      link(e.origin,e.source),cell(e.quote),cell(e.stage)
    ]),'Подтверждающих источников пока нет.'))+
      section('Проверки',listTable(['Условие','Статус','Попытки','Повтор','Причина'],h.verification.map(v=>[
        cell(v.predicate),stateMark(v.state),fmt(v.attempts),formatDate(v.next_at),cell(v.last_error)
      ]),'Задач для перепроверки пока нет.'))+'</div>');
  }
  if (key==='trend') {
    const t=data.trends[Number(id)];
    return modal(t.topic,kv(t.payload));
  }
  if (key==='audit') {
    const event=data.items.find(x=>x.id===Number(id));
    const flat=x=>Object.fromEntries((function walk(v,p){return v&&typeof v==='object'&&!Array.isArray(v)?Object.entries(v).flatMap(([k,w])=>walk(w,p?p+'.'+k:k)):[[p,Array.isArray(v)?v.join(', '):v]];})(x??{},''));
    const before=flat(event.before), after=flat(event.after);
    const keys=[...new Set([...Object.keys(before),...Object.keys(after)])].filter(Boolean);
    return modal('Изменение настроек',listTable(['Параметр','Было','Стало'],keys.map(k=>[
      '<span class="mono">'+cell(k)+'</span>',cell(before[k]),String(before[k])===String(after[k])?cell(after[k]):'<b>'+cell(after[k])+'</b>'
    ]),'Изменений нет.'));
  }
}
