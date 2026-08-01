const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#039;'}[c]));
let orders = [];
let archives = [];
let currentView = 'active';
let currentFilter = 'all';
let currentLocation = 'all';
let isRefreshingAll = false;

const FILTERS = {
  all: 'Toutes les commandes',
  ready: 'Prêtes à récupérer',
  urgent: 'À retirer rapidement',
  transit: 'En route',
  preparing: 'En préparation',
  problem: 'Problèmes',
  delivered: 'Terminées'
};

async function load(){
  try{
    const [ordersResponse, archivesResponse, statsResponse] = await Promise.all([
      fetch('/api/orders', {cache:'no-store'}),
      fetch('/api/archives', {cache:'no-store'}),
      fetch('/api/learning-stats', {cache:'no-store'})
    ]);
    if(!ordersResponse.ok || !archivesResponse.ok) throw new Error('Serveur indisponible');
    orders = await ordersResponse.json();
    archives = await archivesResponse.json();
    const stats = statsResponse.ok ? await statsResponse.json() : {deliveries_analyzed:0,milestone_samples:0};
    $('archiveCount').textContent = archives.length;
    $('learningStats').textContent = `Historique d’apprentissage : ${stats.deliveries_analyzed} livraison${stats.deliveries_analyzed > 1 ? 's' : ''} analysée${stats.deliveries_analyzed > 1 ? 's' : ''} · ${stats.milestone_samples} délai${stats.milestone_samples > 1 ? 's' : ''} enregistré${stats.milestone_samples > 1 ? 's' : ''}`;
    render();
    renderArchives();
    updateFreshnessBanner();
  }catch(error){
    showGlobalConnectionError(error);
  }
}

function showView(view){
  currentView=view;
  const active=view==='active';
  $('orders').classList.toggle('hidden', !active);
  $('archivesPanel').classList.toggle('hidden', active);
  $('summary').classList.toggle('hidden', !active);
  document.querySelector('.toolbar')?.classList.toggle('hidden', !active);
  $('activeFilter').classList.toggle('hidden', !active);
  $('tripAdvice').classList.toggle('hidden', !active);
  $('refreshAllBtn').classList.toggle('hidden', !active);
  $('freshnessBanner').classList.toggle('hidden', !active);
  $('showActiveBtn').classList.toggle('selected', active);
  $('showArchivesBtn').classList.toggle('selected', !active);
}


function parseIsoDate(value){
  if(!value) return null;
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? null : d;
}

function ageMinutes(value){
  const d = parseIsoDate(value);
  if(!d) return Infinity;
  return Math.max(0, (Date.now() - d.getTime()) / 60000);
}

function humanAge(minutes){
  if(!Number.isFinite(minutes)) return 'jamais';
  if(minutes < 1) return 'à l’instant';
  if(minutes < 60) return `il y a ${Math.floor(minutes)} min`;
  const hours = Math.floor(minutes / 60);
  const mins = Math.floor(minutes % 60);
  if(hours < 24) return `il y a ${hours} h${mins ? ` ${mins} min` : ''}`;
  const days = Math.floor(hours / 24);
  return `il y a ${days} jour${days > 1 ? 's' : ''}`;
}

function orderFreshness(order){
  const successAge = ageMinutes(order.last_success_iso);
  const failed = order.last_check_ok === false && Boolean(order.last_check_iso);
  return {successAge, failed};
}

function updateFreshnessBanner(){
  const banner = $('freshnessBanner');
  if(!banner) return;
  const active = orders.filter(o => o.status !== 'delivered');
  const failed = active.filter(o => orderFreshness(o).failed);
  const never = active.filter(o => !o.last_success_iso);
  const ages = active.map(o => ageMinutes(o.last_success_iso)).filter(Number.isFinite);
  const oldestAge = ages.length ? Math.max(...ages) : Infinity;

  let cls='fresh', icon='✅', title='Statuts à jour', detail='';
  if(isRefreshingAll){
    cls='warning'; icon='🔄'; title='Actualisation en cours…';
    detail='Les liens Hacoo sont en train d’être vérifiés. Ne fermez pas le programme.';
  }else if(failed.length){
    cls='failed'; icon='⚠️'; title=`${failed.length} vérification${failed.length > 1 ? 's ont' : ' a'} échoué`;
    detail=`Le dernier statut fiable est conservé. Actualisez à nouveau avant de vous fier aux informations.`;
  }else if(never.length){
    cls='stale'; icon='❗'; title=`${never.length} commande${never.length > 1 ? 's n’ont' : ' n’a'} jamais été vérifiée correctement`;
    detail='Cliquez sur « Actualiser maintenant » pour obtenir un premier statut fiable.';
  }else if(oldestAge > 60){
    cls='stale'; icon='🔴'; title='Informations trop anciennes';
    detail=`La commande la moins récente a été vérifiée ${humanAge(oldestAge)}. Actualisez avant de vous déplacer.`;
  }else if(oldestAge > 20){
    cls='warning'; icon='🟠'; title='Actualisation recommandée';
    detail=`La commande la moins récente a été vérifiée ${humanAge(oldestAge)}. Une nouvelle vérification est conseillée.`;
  }else{
    cls='fresh'; icon='🟢'; title='Statuts à jour';
    detail=active.length ? `Toutes les commandes actives ont été vérifiées récemment. La plus ancienne vérification date de ${humanAge(oldestAge)}.` : 'Aucune commande active à vérifier.';
  }

  banner.className=`freshness-banner ${cls}`;
  banner.querySelector('.freshness-icon').textContent=icon;
  $('freshnessTitle').textContent=title;
  $('freshnessDetail').textContent=detail;
  const btn=$('freshnessRefreshBtn');
  if(btn){ btn.disabled=isRefreshingAll; btn.textContent=isRefreshingAll ? 'Vérification…' : '↻ Actualiser maintenant'; }
}

function showGlobalConnectionError(error){
  const banner=$('freshnessBanner');
  if(!banner) return;
  banner.className='freshness-banner failed';
  banner.querySelector('.freshness-icon').textContent='🔌';
  $('freshnessTitle').textContent='Application inaccessible';
  $('freshnessDetail').textContent='Impossible de joindre le programme. Vérifiez qu’il est toujours lancé sur le PC.';
}

function parseTrackingDate(value){
  if(!value) return null;
  const m = String(value).match(/(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?/);
  if(!m) return null;
  const d = new Date(Number(m[1]), Number(m[2])-1, Number(m[3]), Number(m[4]), Number(m[5]), Number(m[6] || 0));
  return Number.isNaN(d.getTime()) ? null : d;
}

function readyDeadline(order){
  if(order.status !== 'ready') return null;
  const arrived = parseTrackingDate(order.ready_since || order.event_date);
  if(!arrived) return null;
  // Le jour d'arrivée compte comme le jour 1 : la date limite est donc
  // le 5e jour inclus, soit 4 jours calendaires après l'arrivée.
  // setDate() gère correctement les changements de mois et d'année.
  const deadline = new Date(arrived);
  deadline.setDate(deadline.getDate() + 4);
  return deadline;
}

function remainingInfo(order){
  const deadline = readyDeadline(order);
  if(!deadline) return null;
  const diff = deadline.getTime() - Date.now();
  const hours = Math.ceil(diff / 3600000);
  if(hours <= 0) return {hours, className:'expired', label:'Délai probablement dépassé', detail:`Échéance : ${formatDate(deadline)}`};
  if(hours <= 24) return {hours, className:'critical', label:`Moins de ${hours} h restantes`, detail:`À retirer avant le ${formatDate(deadline)}`};
  const days = Math.ceil(hours / 24);
  if(days <= 2) return {hours, className:'urgent', label:`${days} jour${days > 1 ? 's' : ''} restant${days > 1 ? 's' : ''}`, detail:`À retirer avant le ${formatDate(deadline)}`};
  return {hours, className:'safe', label:`${days} jours restants`, detail:`À retirer avant le ${formatDate(deadline)}`};
}

function formatDate(d){
  return new Intl.DateTimeFormat('fr-FR',{day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit'}).format(d);
}


function orderPlace(o){
  return (o.delivery_place || o.locker || 'Lieu non renseigné').trim();
}

function startOfDay(d=new Date()){
  return new Date(d.getFullYear(), d.getMonth(), d.getDate());
}

function predictedArrivalDate(o){
  return parseTrackingDate((o.arrival_prediction || {}).datetime || '');
}

function predictedReadyDate(o){
  if(o.status === 'ready' || o.status === 'delivered') return null;
  return parseTrackingDate((o.availability_prediction || {}).datetime || '');
}

function isTomorrow(d){
  if(!d) return false;
  const tomorrow = startOfDay();
  tomorrow.setDate(tomorrow.getDate()+1);
  return startOfDay(d).getTime() === tomorrow.getTime();
}

function readyMoment(order){
  if(order.status !== 'ready' && order.status !== 'delivered') return null;
  return parseTrackingDate(order.ready_since || order.event_date || '');
}

function addCalendarDays(date, days){
  const result = new Date(date);
  result.setDate(result.getDate() + days);
  return result;
}

function formatDay(date){
  return new Intl.DateTimeFormat('fr-FR', {weekday:'long', day:'2-digit', month:'long'}).format(date);
}

function endOfDay(date){
  const result = new Date(date);
  result.setHours(23,59,59,999);
  return result;
}

function calendarDaysBetween(a, b){
  const aa=startOfDay(a).getTime();
  const bb=startOfDay(b).getTime();
  return Math.round((bb-aa)/86400000);
}

function groupingHistory(){
  // L'application observe les dates réelles de disponibilité conservées dans
  // l'historique. Elle vérifie combien de fois un autre colis est arrivé dans
  // les trois jours suivant un premier colis.
  const moments=orders.map(readyMoment).filter(Boolean).sort((a,b)=>a-b);
  if(moments.length < 3) return {samples:Math.max(0,moments.length-1), rate:null};
  let successes=0, samples=0;
  for(let i=0;i<moments.length-1;i++){
    samples++;
    const limit=addCalendarDays(moments[i],3);
    if(moments.slice(i+1).some(d=>d>moments[i] && d<=endOfDay(limit))) successes++;
  }
  return {samples, rate:samples ? Math.round(successes*100/samples) : null};
}

function pickupPlan(){
  const ready=orders.filter(o=>o.status==='ready').map(o=>({order:o,date:readyMoment(o)})).filter(x=>x.date).sort((a,b)=>a.date-b.date);
  if(!ready.length) return null;
  const first=ready[0];
  // Jour d'arrivée = jour 1. On attend au maximum trois jours calendaires,
  // puis on va chercher le colis au 4e jour. Cela garde un jour de sécurité
  // avant la limite Hacoo de cinq jours.
  const recommended=addCalendarDays(first.date,3);
  const officialDeadline=addCalendarDays(first.date,4);
  const predictedBefore=orders.filter(o=>o.status!=='ready' && o.status!=='delivered').filter(o=>{
    const d=predictedReadyDate(o) || predictedArrivalDate(o);
    return d && d<=endOfDay(recommended);
  });
  const history=groupingHistory();
  const readyPlaces=[...new Set(ready.map(x=>orderPlace(x.order)))];
  const predictedPlaces=[...new Set(predictedBefore.map(orderPlace))];
  return {first,recommended,officialDeadline,predictedBefore,history,readyPlaces,predictedPlaces};
}

function renderTripAdvice(){
  const box = $('tripAdvice');
  if(!box) return;
  const plan=pickupPlan();
  if(!plan){
    box.innerHTML='<div class="pickup-plan neutral"><div class="pickup-plan-icon">🤖</div><div><strong>Conseil de retrait</strong><span>Le délai commencera dès que le premier colis sera réellement disponible. Ensuite, l’application vous laissera attendre au maximum trois jours pour donner le temps aux autres colis d’arriver.</span></div></div>';
    return;
  }
  const now=new Date();
  const days=calendarDaysBetween(now, plan.recommended);
  let level='wait', icon='🟢', headline='', action='';
  if(now>endOfDay(plan.officialDeadline)){
    level='urgent'; icon='🔴'; headline='Délai probablement dépassé'; action='Vérifiez immédiatement le suivi Hacoo.';
  }else if(startOfDay(now)>=startOfDay(plan.recommended)){
    level='go'; icon='🚗'; headline='Va chercher tes colis aujourd’hui'; action='Tu as attendu le maximum conseillé. N’attends pas davantage.';
  }else{
    headline=`Attends encore ${days} jour${days>1?'s':''}`;
    action=`Va les chercher au plus tard ${formatDay(plan.recommended)}.`;
  }
  const placeText=plan.readyPlaces.length>1
    ? `${plan.readyPlaces.length} lieux de retrait sont déjà concernés.`
    : `Lieu actuel : ${plan.readyPlaces[0] || 'non renseigné'}.`;
  const extra=plan.predictedBefore.length
    ? `${plan.predictedBefore.length} autre${plan.predictedBefore.length>1?'s colis pourraient':' colis pourrait'} arriver d’ici là${plan.predictedPlaces.length ? `, y compris à ${plan.predictedPlaces.join(' / ')}` : ''}. ${placeText}`
    : `Aucun autre colis n’est encore prévu avant cette date, mais la marge de trois jours est conservée. ${placeText}`;
  const learned=plan.history.rate===null
    ? `Apprentissage en cours (${plan.history.samples} comparaison${plan.history.samples>1?'s':''}).`
    : `Historique : ${plan.history.rate}% des premiers colis ont été suivis d’un autre sous trois jours (${plan.history.samples} cas observés).`;
  box.innerHTML=`<div class="pickup-plan ${level}">
    <div class="pickup-plan-icon">${icon}</div>
    <div class="pickup-plan-main">
      <strong>${esc(headline)}</strong>
      <span>${esc(action)} ${esc(extra)}</span>
      <div class="pickup-plan-grid">
        <div><small>Premier colis disponible</small><b>${esc(formatDate(plan.first.date))}</b></div>
        <div><small>Jour conseillé</small><b>${esc(formatDay(plan.recommended))}</b></div>
        <div><small>Limite Hacoo estimée</small><b>${esc(formatDay(plan.officialDeadline))}</b></div>
      </div>
      <small class="learning-note">🤖 ${esc(learned)}</small>
    </div>
  </div>`;
}
function normalizedPlaceKey(value){
  return String(value || 'Lieu non renseigné')
    .normalize('NFD').replace(/[\u0300-\u036f]/g,'')
    .toLowerCase().replace(/[^a-z0-9]+/g,' ').trim() || 'lieu non renseigne';
}

function readyLocationGroups(){
  const groups=new Map();
  for(const order of orders.filter(o=>o.status==='ready')){
    const label=orderPlace(order);
    const key=normalizedPlaceKey(label);
    if(!groups.has(key)) groups.set(key,{key,label,orders:[]});
    groups.get(key).orders.push(order);
  }
  return [...groups.values()].sort((a,b)=>b.orders.length-a.orders.length || a.label.localeCompare(b.label,'fr'));
}

function renderLocationSummary(){
  const host=$('locationSummary');
  if(!host) return;
  const groups=readyLocationGroups();
  const visible=currentFilter==='ready' && groups.length>0;
  host.classList.toggle('hidden', !visible);
  if(!visible){host.innerHTML='';return;}
  const total=groups.reduce((sum,g)=>sum+g.orders.length,0);
  const cards=[
    `<button class="location-card total ${currentLocation==='all'?'selected':''}" onclick="setLocationFilter('all')"><b>${total}</b><strong>Total à récupérer</strong><span>Tous les lieux réunis</span></button>`,
    ...groups.map(g=>`<button class="location-card ${currentLocation===g.key?'selected':''}" onclick='setLocationFilter(${JSON.stringify(g.key)})'><b>${g.orders.length}</b><strong>📍 ${esc(g.label)}</strong><span>${g.orders.length} colis à ce lieu</span></button>`)
  ];
  host.innerHTML=`<div class="location-summary-title"><strong>Choisir un lieu de retrait</strong><span>Le conseil intelligent reste calculé avec tous les lieux.</span></div>${cards.join('')}`;
}

function inFilter(o){
  const rem = remainingInfo(o);
  const predicted = predictedReadyDate(o);
  if(currentFilter === 'all') return true;
  if(currentFilter === 'ready') return o.status === 'ready';
  if(currentFilter === 'urgent') return o.status === 'ready' && rem && rem.hours <= 48;
  if(currentFilter === 'transit') return ['transit','distribution_center','delivery'].includes(o.status);
  if(currentFilter === 'preparing') return ['preparing','packed','unknown'].includes(o.status);
  if(currentFilter === 'problem') return ['problem','error'].includes(o.status);
  if(currentFilter === 'delivered') return o.status === 'delivered';
  return true;
}

function priorityRank(o){
  if(o.status === 'ready') return 0;
  if(['problem','error'].includes(o.status)) return 1;
  if(o.status === 'delivery') return 2;
  if(o.status === 'distribution_center') return 3;
  if(o.status === 'transit') return 3;
  if(['packed','preparing','unknown'].includes(o.status)) return 4;
  if(o.status === 'delivered') return 9;
  return 8;
}

function sortedOrders(list){
  const mode = $('sort')?.value || 'priority';
  return [...list].sort((a,b) => {
    if(mode === 'newest') return Number(b.id || 0) - Number(a.id || 0);
    if(mode === 'status') return String(a.status_label || '').localeCompare(String(b.status_label || ''), 'fr');

    // Les colis prêts restent toujours tout en haut.
    const readyRank = (a.status === 'ready' ? 0 : 1) - (b.status === 'ready' ? 0 : 1);
    if(readyRank !== 0) return readyRank;

    // Puis classement du plus grand pourcentage au plus petit.
    const progressDiff = orderProgress(b) - orderProgress(a);
    if(progressDiff !== 0) return progressDiff;

    // En cas d'égalité, les problèmes passent avant, puis les plus récents.
    const rank = priorityRank(a) - priorityRank(b);
    if(rank !== 0) return rank;
    return Number(b.id || 0) - Number(a.id || 0);
  });
}

function setFilter(filter){
  currentFilter = filter;
  render();
}

function renderSummary(){
  const total = orders.length;
  const ready = orders.filter(o => o.status === 'ready').length;
  const urgent = orders.filter(o => {
    const rem = remainingInfo(o);
    return o.status === 'ready' && rem && rem.hours <= 48;
  }).length;
  const transit = orders.filter(o => ['transit','distribution_center','delivery'].includes(o.status)).length;
  const preparing = orders.filter(o => ['preparing','packed','unknown'].includes(o.status)).length;
  const problem = orders.filter(o => ['problem','error'].includes(o.status)).length;

  const cards = [
    ['all', total, 'Total', 'Toutes les commandes'],
    ['ready', ready, 'À récupérer', 'Uniquement les colis au locker'],
    ['urgent', urgent, 'Urgentes', 'Moins de 48 h restantes'],
    ['transit', transit, 'En route', 'Transit, centre et livraison'],
    ['preparing', preparing, 'Préparation', 'Entrepôt et conditionnement'],
    ['problem', problem, 'Problèmes', 'Erreurs et retards']
  ];
  $('summary').innerHTML = cards.map(([key,count,title,sub]) => `
    <button class="summary-card ${currentFilter === key ? 'selected' : ''} ${key}" onclick="setFilter('${key}')">
      <b>${count}</b><span>${title}</span><small>${sub}</small>
    </button>`).join('');
}

function render(){
  renderTripAdvice();
  renderLocationSummary();
  renderSummary();
  const query = ($('search')?.value || '').trim().toLowerCase();
  let list = orders.filter(inFilter).filter(o => {
    if(currentFilter==='ready' && currentLocation!=='all' && normalizedPlaceKey(orderPlace(o))!==currentLocation) return false;
    const hay = [o.name,o.email,o.status_label,o.event_title,o.event_detail,o.locker,o.delivery_place,o.eta].join(' ').toLowerCase();
    return !query || hay.includes(query);
  });
  list = sortedOrders(list);

  const selectedGroup=readyLocationGroups().find(g=>g.key===currentLocation);
  $('activeFilter').innerHTML = currentFilter === 'all'
    ? `<strong>${list.length}</strong> commande${list.length > 1 ? 's' : ''} affichée${list.length > 1 ? 's' : ''}`
    : `<span>Filtre : <strong>${esc(FILTERS[currentFilter])}${selectedGroup ? ` · ${esc(selectedGroup.label)}` : ''}</strong></span><button onclick="setFilter('all')">Afficher tout</button>`;

  if(!list.length){
    $('orders').innerHTML = '<div class="empty">Aucune commande dans cette catégorie.</div>';
    return;
  }

  $('orders').innerHTML = `
    <div class="table-head">
      <span>Article et e-mail</span><span>Statut actuel</span><span>Retrait / arrivée</span><span>Actions</span>
    </div>
    ${list.map(renderOrder).join('')}`;
}

function orderProgress(o){
  if(Number.isFinite(Number(o.progress))) return Math.max(0, Math.min(100, Number(o.progress)));
  if(['ready','delivered'].includes(o.status)) return 100;
  if(o.status === 'delivery') return 90;
  if(o.status === 'distribution_center') return 72;
  if(o.status === 'transit') return 45;
  if(o.status === 'packed') return 18;
  if(o.status === 'preparing') return 8;
  return 0;
}

function renderOrder(o){
  const detail = o.event_detail || o.detail || '';
  const rem = remainingInfo(o);
  const predicted = predictedReadyDate(o);
  const arrival = predictedArrivalDate(o);
  const arrivalInfo = o.arrival_prediction || {};
  const personalPickupDay = o.status === 'ready' && readyMoment(o) ? addCalendarDays(readyMoment(o), 3) : null;
  const pickup = rem
    ? `<div class="deadline ${rem.className}"><strong>${startOfDay(new Date()) >= startOfDay(personalPickupDay) ? 'À récupérer maintenant' : 'Attente conseillée'}</strong><small>${startOfDay(new Date()) >= startOfDay(personalPickupDay) ? 'Le délai maximal conseillé est atteint.' : `Va le chercher au plus tard ${esc(formatDay(personalPickupDay))}.`}</small><small>${esc(rem.detail)}</small></div>`
    : arrival
      ? `<div class="eta learned"><span>Notre arrivée estimée</span><strong>${esc(new Intl.DateTimeFormat('fr-FR',{weekday:'long',day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}).format(arrival))}</strong><small>Confiance ${esc(arrivalInfo.confidence ?? 60)}% · ${esc(arrivalInfo.source || 'apprentissage en cours')}</small></div>`
      : (o.status === 'preparing' || o.status === 'packed')
        ? `<span class="muted">Estimation disponible dès le transit</span>`
        : `<span class="muted">Pas encore assez de données</span>`;

  const pickupCode = o.pickup_code
    ? `<div class="pickup-code found"><small>🔐 Code de retrait</small><strong>${esc(o.pickup_code)}</strong><button onclick='copyPickupCode(${JSON.stringify(o.pickup_code)}, this)'>Copier le code</button>${o.pickup_email_subject ? `<em>${esc(o.pickup_email_subject)}</em>` : ''}</div>`
    : o.status === 'ready'
      ? `<div class="pickup-code waiting"><small>📧 Code de retrait</small><strong>Recherche automatique…</strong><span>${esc(o.pickup_code_error || 'La boîte e-mail sera vérifiée automatiquement.')}</span><button onclick="refreshPickupCode(${o.id}, this)">Vérifier maintenant</button></div>`
      : '';

  const freshness = orderFreshness(o);
  const staleClass = freshness.failed ? 'failed-order' : freshness.successAge > 20 ? 'stale-order' : '';
  const ageClass = freshness.successAge > 60 ? 'very-old' : freshness.successAge > 20 ? 'old' : '';
  const warning = freshness.failed
    ? `<div class="data-warning">⚠️ Vérification non fiable : statut inconnu ou lecture impossible. Le dernier statut fiable est conservé.</div>`
    : freshness.successAge > 60
      ? `<div class="data-warning">⚠️ Ce statut date de plus d’une heure. Actualisez avant de vous déplacer.</div>`
      : '';

  return `<article class="order ${o.status === 'ready' ? 'ready-order' : ''} ${staleClass}">
    <div class="identity">
      <h2>${esc(o.name)}</h2>
      <button class="email-copy" onclick='copyText(${JSON.stringify(o.email)}, this)' title="Copier l’e-mail">📧 ${esc(o.email)}</button>
      ${(o.delivery_place || o.locker) ? `<small class="locker">📍 ${esc(orderPlace(o))}</small>` : '<small class="locker missing">📍 Lieu non renseigné</small>'}
    </div>

    <div class="tracking">
      <span class="badge ${esc(o.status)}">${esc(o.status_label)}</span>
      <div class="progress-wrap" title="Avancement estimé : ${orderProgress(o)}%"><div class="progress-bar"><span style="width:${orderProgress(o)}%"></span></div><small>${orderProgress(o)}%</small></div>
      <strong>${esc(o.event_title || 'Dernière étape')}</strong>
      ${detail ? `<p>${esc(detail)}</p>` : ''}
      ${o.event_date ? `<time>🕒 Dernière étape : ${esc(o.event_date)}</time>` : ''}
      ${o.status === 'ready' && o.ready_since ? `<time class="pickup-start">⏳ Début des 5 jours : ${esc(o.ready_since)}</time>` : ''}
      ${predicted ? `<div class="prediction">📅 Disponibilité prévue : <strong>${esc(new Intl.DateTimeFormat('fr-FR',{weekday:'long',day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}).format(predicted))}</strong> · confiance ${esc((o.availability_prediction||{}).confidence ?? 70)}%<small>${esc((o.availability_prediction||{}).source || '')}</small></div>` : ''}
      ${warning}
    </div>

    <div class="pickup">${pickup}${pickupCode}</div>

    <div class="actions">
      <a href="${esc(o.final_url || o.url)}" target="_blank" rel="noopener">Voir le suivi</a>
      <button class="refresh" onclick="refreshOne(${o.id}, this)">↻ Actualiser</button>
      <button class="place-edit" onclick="editPlace(${o.id})">📍 Modifier le lieu</button>
      <button class="recovered" onclick="markRecovered(${o.id})">✅ Commande récupérée</button>
      <button class="delete" onclick="removeOne(${o.id})">Supprimer</button>
      <small class="check-age ${ageClass}">Dernier succès : ${esc(humanAge(freshness.successAge))}</small>
      ${freshness.failed ? `<small class="check-age very-old">Dernier essai échoué : ${esc(o.last_check || '')}</small>` : ''}
    </div>
  </article>`;
}

async function copyPickupCode(code, btn){
  await navigator.clipboard.writeText(code);
  const old=btn.textContent;
  btn.textContent='✅ Copié';
  setTimeout(()=>btn.textContent=old,1300);
}

async function refreshPickupCode(id, btn){
  const old=btn.textContent;
  btn.disabled=true;
  btn.textContent='Recherche…';
  try{
    const r=await fetch(`/api/orders/${id}/pickup-code`,{method:'POST'});
    const d=await r.json();
    if(!r.ok){alert(d.error||'Impossible de consulter la boîte e-mail.');return;}
    await load();
    if(!d.pickup_code) alert(d.pickup_code_error||'Aucun code trouvé pour le moment.');
  }finally{
    btn.disabled=false;
    btn.textContent=old;
  }
}

async function editPlace(id){
  const order=orders.find(o=>o.id===id);
  if(!order) return;
  const value=prompt('Nom du point relais ou du lieu de livraison :', orderPlace(order)==='Lieu non renseigné' ? '' : orderPlace(order));
  if(value===null) return;
  const r=await fetch(`/api/orders/${id}`, {method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({delivery_place:value.trim()})});
  const d=await r.json();
  if(!r.ok){alert(d.error||'Impossible de modifier le lieu');return;}
  await load();
}

async function copyText(text, btn){
  await navigator.clipboard.writeText(text);
  const old = btn.innerHTML;
  btn.innerHTML = '✅ E-mail copié';
  setTimeout(() => btn.innerHTML = old, 1300);
}

async function addOrder(){
  const payload = {name:$('name').value.trim(), email:$('email').value.trim(), url:$('url').value.trim()};
  const r = await fetch('/api/orders', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  const d = await r.json();
  if(!r.ok){ alert(d.error || 'Erreur'); return; }
  $('name').value=''; $('email').value=''; $('url').value='';
  await load(); setTimeout(load, 10000);
}

async function refreshOne(id, btn){
  const old = btn?.textContent;
  if(btn){ btn.disabled = true; btn.textContent = 'Ajout à la file…'; }
  try{
    const r = await fetch(`/api/orders/${id}/refresh`, {method:'POST'});
    const d = await r.json();
    if(!r.ok){ throw new Error(d.error || 'Actualisation impossible'); }
    if(btn){ btn.textContent = d.already_running ? 'Déjà en cours…' : 'Lecture en cours…'; }
    // La lecture Playwright se fait dans la file serveur. L'interface se remet à
    // jour automatiquement sans bloquer la requête HTTP pendant plusieurs minutes.
    setTimeout(load, 4000);
    setTimeout(load, 12000);
    setTimeout(load, 30000);
  }catch(error){
    showGlobalConnectionError(error);
  }finally{
    setTimeout(() => {
      if(btn){ btn.disabled = false; btn.textContent = old; }
    }, 2500);
  }
}

async function refreshAll(){
  if(isRefreshingAll) return;
  isRefreshingAll = true;
  const btn = $('refreshAllBtn');
  if(btn){ btn.disabled = true; btn.textContent = 'Démarrage…'; }
  updateFreshnessBanner();
  try{
    const r = await fetch('/api/orders/refresh-due', {method:'POST'});
    const d = await r.json();
    if(!r.ok){ throw new Error(d.error || 'Actualisation impossible'); }
    await monitorRefreshAll();
  }catch(error){
    showGlobalConnectionError(error);
    isRefreshingAll = false;
    if(btn){ btn.disabled = false; btn.textContent = 'Actualiser tout'; }
  }
}

async function monitorRefreshAll(){
  const btn = $('refreshAllBtn');
  let finished = false;
  while(!finished){
    const r = await fetch('/api/orders/refresh-all-status', {cache:'no-store'});
    const state = await r.json();
    if(!r.ok) throw new Error(state.error || 'Progression indisponible');

    const total = Number(state.total || 0);
    const completed = Number(state.completed || 0);
    if(btn){
      btn.textContent = state.running
        ? `Actualisation ${Math.min(completed + 1, total)}/${total}${state.current_order_name ? ` – ${state.current_order_name}` : ''}`
        : total ? `Terminé : ${completed}/${total}` : 'Aucune commande à vérifier';
    }
    await load();
    finished = !state.running;
    if(!finished) await new Promise(resolve => setTimeout(resolve, 3000));
  }

  isRefreshingAll = false;
  setTimeout(() => {
    if(btn){ btn.disabled = false; btn.textContent = 'Actualiser tout'; }
    updateFreshnessBanner();
  }, 1800);
}

async function removeOne(id){
  if(confirm('Supprimer cette commande active ? Les délais déjà appris resteront enregistrés.')){
    await fetch(`/api/orders/${id}`, {method:'DELETE'}); await load();
  }
}

async function markRecovered(id){
  if(!confirm('Confirmer que cette commande a été récupérée ? Elle sera déplacée dans Archives.')) return;
  const r=await fetch(`/api/orders/${id}/archive`, {method:'POST'});
  const d=await r.json();
  if(!r.ok){alert(d.error||'Archivage impossible');return;}
  await load();
}

function archiveDate(o){
  const d=parseIsoDate(o.archived_at);
  return d ? new Intl.DateTimeFormat('fr-FR',{dateStyle:'medium',timeStyle:'short'}).format(d) : 'Date inconnue';
}

function renderArchives(){
  const panel=$('archivesPanel');
  if(!archives.length){panel.innerHTML='<div class="empty">Aucune commande archivée.</div>';return;}
  panel.innerHTML=`<div class="table-head"><span>Article et e-mail</span><span>Dernier statut</span><span>Archivage</span><span>Actions</span></div>${archives.map(o=>`
    <article class="order archive-order">
      <div class="identity"><h2>${esc(o.name)}</h2><small>📧 ${esc(o.email)}</small><small class="locker">📍 ${esc(orderPlace(o))}</small>${o.pickup_code ? `<div class="archive-code">🔐 Code : <strong>${esc(o.pickup_code)}</strong></div>` : ''}</div>
      <div class="tracking"><span class="badge delivered">Archivée</span><strong>${esc(o.event_title||o.status_label||'Commande récupérée')}</strong>${o.event_detail?`<p>${esc(o.event_detail)}</p>`:''}</div>
      <div class="archive-meta"><strong>Récupérée / archivée</strong><span>${esc(archiveDate(o))}</span><span>Les données d’apprentissage sont conservées.</span></div>
      <div class="actions"><a href="${esc(o.final_url||o.url)}" target="_blank" rel="noopener">Voir le suivi</a><button class="restore" onclick="restoreArchive(${o.id})">↩ Restaurer</button><button class="delete" onclick="deleteArchive(${o.id})">Supprimer définitivement</button></div>
    </article>`).join('')}`;
}

async function restoreArchive(id){
  const r=await fetch(`/api/archives/${id}/restore`,{method:'POST'}); const d=await r.json();
  if(!r.ok){alert(d.error||'Restauration impossible');return;}
  await load(); showView('active');
}

async function deleteArchive(id){
  if(!confirm('Supprimer définitivement cette archive ? Les statistiques déjà apprises resteront conservées.')) return;
  const r=await fetch(`/api/archives/${id}`,{method:'DELETE'}); const d=await r.json();
  if(!r.ok){alert(d.error||'Suppression impossible');return;}
  await load();
}

load();
setInterval(load, 30000);
setInterval(updateFreshnessBanner, 1000);
