const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = (v, suffix='') => v == null ? '—' : `${esc(v)}${suffix}`;
const when = t => t ? esc(t.replace('T',' ').replace('Z','')) : '—';
let data = null, selected = null, selectedFlight = null, flights = [], airportMarkers = [], destinationMarker = null, routeLine = null, map, flightRequest = 0;
let weatherRequest = 0;
if (window.L) {
  map = L.map('map', {zoomControl:false, scrollWheelZoom:false}).setView([38.6,-97], 4);
  L.control.zoom({position:'bottomright'}).addTo(map);
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {attribution:'&copy; OpenStreetMap contributors',maxZoom:19}).addTo(map);
} else { $('map').textContent = 'Карта недоступна: проверьте подключение к интернету.'; }
const warning = a => ['IFR','LIFR'].includes(a.flt_cat);
const badge = a => `<span class="badge ${warning(a) ? 'warn' : ''}">${esc(a.flt_cat || 'НЕТ ДАННЫХ')}</span>`;
function airportConditions(a, events, forecast) {
  const notable=(forecast?.details||'').split(';').map(s=>s.trim()).filter(s=>s && !s.startsWith('вероятность отмены'));
  const items=[];
  if(a.wspd_kt!=null)items.push(`Ветер ${a.wspd_kt} уз${a.wgst_kt!=null ? `, порывы до ${a.wgst_kt} уз` : ''}`);
  if(a.visib_sm!=null)items.push(`Видимость ${a.visib_sm} миль`);
  if(a.flt_cat)items.push(`Категория полётов ${a.flt_cat}`);
  if(a.wx_string)items.push(`Явления по METAR: ${a.wx_string}`);
  if(data.nas_updated)items.push(events.length ? `FAA: событий ${events.length}` : 'FAA: событий для аэропорта нет');
  return `${notable.length?`<div class="risk-factors"><span>ФАКТОРЫ ПРИ РАСЧЁТЕ</span><div class="risk-factors-list">${notable.map(s=>`<div class="risk-factor">${esc(s.charAt(0).toUpperCase()+s.slice(1))}</div>`).join('')}</div><p class="risk-context">Обстановка на момент расчёта · ${when(forecast.scored_at)} UTC</p></div>`:''}<div class="risk-factors"><span>ПОСЛЕДНИЕ СВОДКИ</span>${items.length?`<div class="risk-factors-list">${items.map(s=>`<div class="risk-factor">${esc(s)}</div>`).join('')}</div>`:'<p class="risk-context">Сводки пока недоступны</p>'}<p class="risk-context">METAR: ${a.obs_time?when(a.obs_time)+' UTC':'нет данных'} · FAA: ${data.nas_updated?when(data.nas_updated)+' UTC':'нет данных'}</p></div>`;
}
function drawAirports() {
  if (!map || !data) return;
  airportMarkers.forEach(marker=>map.removeLayer(marker)); airportMarkers=[];
  data.airports.filter(a=>a.lat!=null&&a.lon!=null).forEach(a=>{
    const icon=L.divIcon({className:'',html:`<div class="airport-pin ${warning(a)?'warn':''} ${selected===a.icao?'selected':''}"><span class="airport-pin-dot"></span><strong>${esc(a.iata||a.icao)}</strong></div>`,iconSize:[62,28],iconAnchor:[10,14]});
    const marker=L.marker([a.lat,a.lon],{icon,zIndexOffset:1000,title:a.name||a.icao}).addTo(map);
    marker.on('click',()=>selectAirport(a.icao)); airportMarkers.push(marker);
  });
}
function showAirport() {
  const a=data.airports.find(x=>x.icao===selected); if(!a)return;
  const events=data.events.filter(e=>e.icao===a.icao||(a.iata&&e.airport_faa===a.iata));
  const forecast=(data.forecasts||[]).find(f=>f.icao===a.icao);
  $('detail').className='detail-body';
  $('detail').innerHTML=`<div class="detail-code">${esc(a.iata||a.icao)}</div><div class="detail-name">${esc(a.name||a.icao)} · ${esc(a.icao)}</div>${badge(a)}<div class="detail-weather">${fmt(a.temp_c,'°')}</div><div class="detail-sub">Температура воздуха · METAR</div><div class="detail-stats"><div><span>ВЕТЕР</span><b>${fmt(a.wspd_kt,' kt')}</b></div><div><span>ВИДИМОСТЬ</span><b>${fmt(a.visib_sm,' mi')}</b></div><div><span>СОБЫТИЯ FAA</span><b>${events.length}</b></div><div><span>СВОДКА UTC</span><b>${a.obs_time?esc(a.obs_time.slice(11,16)):'—'}</b></div></div><div class="raw">${esc(a.raw_text||'Сводка METAR пока недоступна.')}${events.length?'<br><br>FAA: '+events.map(e=>esc(e.reason||e.category)).join('; '):''}</div>${forecast?`<div class="raw">Риск аэропорта: ${Math.round(forecast.score*100)}% · ${esc(forecast.scored_at)}${forecast.details?' · '+esc(forecast.details):''}</div>`:''}`;
  $('risk-detail').className='flight-detail-body';
  $('risk-detail').innerHTML=forecast?`<div class="risk-heading">${esc(a.iata||a.icao)} · риск аэропорта</div><div class="risk-value">${Math.round(forecast.score*100)}%</div><p class="risk-copy">Средний риск отмены или задержки вылета от 15 минут по типовому расписанию.</p>${airportConditions(a,events,forecast)}`:`<div class="risk-heading">${esc(a.iata||a.icao)} · риск аэропорта</div><p class="risk-copy">Оценка модели пока отсутствует.</p>${airportConditions(a,events,null)}`;
}
async function loadWeather(icao) {
  const request=++weatherRequest;
  $('weather-airport').textContent=`/ ${icao}`;
  $('weather-content').className='empty-list';$('weather-content').textContent='Загружаем прогноз…';
  try {
    const response=await fetch(`/api/weather?airport=${encodeURIComponent(icao)}`,{cache:'no-store'});
    if(!response.ok)throw Error(); const rows=await response.json();if(request!==weatherRequest)return;
    if(!rows.length){$('weather-content').textContent='Прогноз погоды пока не получен.';return;}
    $('weather-content').className='';
    $('weather-content').innerHTML=`${temperatureChart(rows)}<div class="weather-table-wrap"><table class="weather-table"><thead><tr><th>ВРЕМЯ · UTC</th><th>ТЕМПЕРАТУРА</th><th>ОСАДКИ</th><th>ВЕТЕР</th><th>ПОРЫВЫ</th></tr></thead><tbody>${rows.map(r=>`<tr><td>${esc(r.valid_time.slice(11,16))}</td><td>${fmt(r.temperature_2m,'°C')}</td><td>${fmt(r.precipitation,' мм')}</td><td>${fmt(r.wind_speed_10m,' kt')}</td><td>${fmt(r.wind_gusts_10m,' kt')}</td></tr>`).join('')}</tbody></table></div><div class="weather-note">Источник: Open-Meteo · прогноз получен ${when(rows[0].fetched_at)} UTC. Время последнего расчёта может отличаться для отдельных часов.</div>`;
  } catch(_){if(request===weatherRequest)$('weather-content').textContent='Не удалось загрузить прогноз погоды.';}
}
function temperatureChart(rows) {
  const values=rows.map(r=>r.temperature_2m).filter(v=>typeof v==='number'&&Number.isFinite(v));
  if(values.length<2)return '';
  const min=Math.min(...values),max=Math.max(...values),span=Math.max(1,max-min);
  let groups=[],current=[];
  rows.forEach((r,i)=>{
    if(typeof r.temperature_2m!=='number'||!Number.isFinite(r.temperature_2m)){if(current.length)groups.push(current);current=[];return;}
    current.push(`${10+i*700/Math.max(1,rows.length-1)},${90-(r.temperature_2m-min)*65/span}`);
  });
  if(current.length)groups.push(current);
  return `<div class="weather-chart"><div class="weather-chart-heading"><span>ТЕМПЕРАТУРА · °C</span><strong>${min}° — ${max}°</strong></div><svg viewBox="0 0 720 110" preserveAspectRatio="none" role="img" aria-label="Прогноз температуры по часам"><path d="M10 90 H710" stroke="#e1eae0" fill="none"/>${groups.filter(g=>g.length>1).map(g=>`<polyline points="${g.join(' ')}" fill="none" stroke="#5d9b6b" stroke-width="3" vector-effect="non-scaling-stroke"/>`).join('')}</svg><div class="weather-chart-labels"><span>${esc(rows[0].valid_time.slice(11,16))} UTC</span><span>${esc(rows[rows.length-1].valid_time.slice(11,16))} UTC</span></div></div>`;
}
async function selectAirport(icao, focus=true) {
  if(!data.airports.some(a=>a.icao===icao))return;
  const changed=selected!==icao; selected=icao;
  if(changed){selectedFlight=null;flights=[];if(destinationMarker&&map)map.removeLayer(destinationMarker);if(routeLine&&map)map.removeLayer(routeLine);destinationMarker=null;routeLine=null;resetFlight();}
  showAirport();drawAirports();
  if(changed)loadWeather(icao);
  const a=data.airports.find(x=>x.icao===icao);
  if(focus&&map&&a.lat!=null&&a.lon!=null)map.flyTo([a.lat,a.lon],6,{duration:1});
  if(!changed)return;
  $('flight-list').innerHTML='<div class="empty-list">Загружаем рейсы…</div>';
  await loadPredictions(icao);
}
async function loadPredictions(icao) {
  const key=f=>`${f.origin_icao}|${f.dest_icao}|${f.carrier}|${f.flight_number}|${f.scheduled_departure_utc}`;
  const previous=selectedFlight?key(selectedFlight):null;
  const request=++flightRequest;
  try { const response=await fetch(`/api/flight-predictions?airport=${encodeURIComponent(icao)}`,{cache:'no-store'}); if(!response.ok)throw Error(); const result=await response.json();if(request!==flightRequest)return; flights=result.map(p=>({...p, callsign:p.carrier+p.flight_number, est_dep_airport:p.origin_icao, est_arr_airport:p.dest_icao, first_seen:p.scheduled_departure_utc, last_seen:p.scheduled_arrival_utc}));const updated=previous&&flights.find(f=>key(f)===previous);if(updated)selectFlight(updated,false);else {selectedFlight=null;renderFlights();if(previous){resetFlight();if(destinationMarker&&map)map.removeLayer(destinationMarker);if(routeLine&&map)map.removeLayer(routeLine);destinationMarker=null;routeLine=null;}} }
  catch(_){if(request===flightRequest)$('flight-list').innerHTML='<div class="empty-list">Не удалось загрузить рейсы.</div>';}
}
function resetFlight() { $('flight-detail').className='flight-detail-empty';$('flight-detail').innerHTML='<div class="flight-symbol">↗</div><h2>Выберите рейс</h2><p>Здесь появятся маршрут, доступные данные и результаты прогноза.</p>'; }
function renderFlights() {
  const q=$('search').value.toLowerCase().trim();
  const filtered=flights.filter(f=>`${f.callsign||''} ${f.icao24} ${f.est_dep_airport||''} ${f.est_arr_airport||''} ${f.arr_iata||''}`.toLowerCase().includes(q));
  $('list-count').textContent=selected?`/ ${flights.length}`:'';
  $('flight-list').innerHTML=filtered.length?filtered.map((f)=>`<button class="flight-row ${selectedFlight===f?'chosen':''}" data-flight="${flights.indexOf(f)}"><span><strong>${esc(f.callsign||f.icao24)}</strong><small>Типовое расписание</small></span><span>${esc(f.dep_iata||f.est_dep_airport||'—')} <i>→</i> ${esc(f.arr_iata||f.est_arr_airport||'—')}</span><span>${when(f.first_seen)}</span><span>↗</span></button>`).join(''):`<div class="empty-list">${selected?'Оценок по рейсам пока нет или поиск не дал результатов.':'Выберите аэропорт на карте, чтобы увидеть рейсы.'}</div>`;
  document.querySelectorAll('.flight-row').forEach(el=>el.addEventListener('click',()=>selectFlight(flights[Number(el.dataset.flight)])));
}
function flightConditions(icao, factors) {
  if(factors)return factors;
  const airport=data.airports.find(a=>a.icao===icao);
  if(!airport||!airport.obs_time)return 'Сводка METAR недоступна';
  const parts=[];
  if(airport.flt_cat)parts.push(airport.flt_cat);
  if(airport.wspd_kt!=null)parts.push(`ветер ${airport.wspd_kt} уз`);
  if(airport.visib_sm!=null)parts.push(`видимость ${airport.visib_sm} миль`);
  return parts.length?`METAR ${airport.obs_time.slice(11,16)} UTC: ${parts.join(', ')}`:'Сводка METAR недоступна';
}
function greatCircle(start, end) {
  const radians=Math.PI/180, degrees=180/Math.PI;
  const vector=([lat,lon])=>[Math.cos(lat*radians)*Math.cos(lon*radians),Math.cos(lat*radians)*Math.sin(lon*radians),Math.sin(lat*radians)];
  const a=vector(start),b=vector(end),angle=Math.acos(Math.max(-1,Math.min(1,a[0]*b[0]+a[1]*b[1]+a[2]*b[2])));
  if(angle<1e-8||Math.abs(Math.sin(angle))<1e-8)return [start,end];
  const points=[];
  for(let i=0;i<=48;i++){
    const t=i/48, left=Math.sin((1-t)*angle)/Math.sin(angle), right=Math.sin(t*angle)/Math.sin(angle);
    const x=left*a[0]+right*b[0],y=left*a[1]+right*b[1],z=left*a[2]+right*b[2];
    let lon=Math.atan2(y,x)*degrees;
    if(points.length){const prior=points[points.length-1][1];while(lon-prior>180)lon-=360;while(lon-prior< -180)lon+=360;}
    points.push([Math.atan2(z,Math.hypot(x,y))*degrees,lon]);
  }
  return points;
}
function selectFlight(f, focus=true) {
  selectedFlight=f;renderFlights();
  if(destinationMarker&&map){map.removeLayer(destinationMarker);destinationMarker=null;}
  if(routeLine&&map){map.removeLayer(routeLine);routeLine=null;}
  const origin=data.airports.find(x=>x.icao===selected);
  const hasRoute=map&&origin&&origin.lat!=null&&origin.lon!=null&&f.arr_lat!=null&&f.arr_lon!=null;
  if(hasRoute){const icon=L.divIcon({className:'',html:`<div class="airport-pin selected"><span class="airport-pin-dot"></span><strong>${esc(f.arr_iata||f.est_arr_airport)}</strong></div>`,iconSize:[62,28],iconAnchor:[10,14]});const path=greatCircle([origin.lat,origin.lon],[f.arr_lat,f.arr_lon]);destinationMarker=L.marker(path[path.length-1],{icon,zIndexOffset:900}).addTo(map);routeLine=L.polyline(path,{color:'#397c50',weight:3,opacity:.8,dashArray:'7 7',interactive:false}).addTo(map);if(focus)map.fitBounds(path,{padding:[50,50],maxZoom:7});}
  if(focus)document.getElementById('map-section').scrollIntoView({behavior:'smooth',block:'start'});
  $('flight-detail').className='flight-detail-body';
  $('flight-detail').innerHTML=`<div class="flight-detail-top"><span>ТИПИЧНОЕ РАСПИСАНИЕ BTS</span><strong>${esc(f.callsign)}</strong><small>Реальное время и выполнение рейса могут отличаться.</small></div><div class="route-block"><div><span>ВЫЛЕТ</span><strong>${esc(f.dep_iata||f.est_dep_airport||'—')}</strong><small>${esc(f.est_dep_airport||'Не определён')}</small></div><div class="route-arrow">→</div><div><span>НАЗНАЧЕНИЕ</span><strong>${esc(f.arr_iata||f.est_arr_airport||'—')}</strong><small>${esc(f.arr_name||f.est_arr_airport||'Не определён')}</small></div></div><div class="flight-facts"><div><span>ОЦЕНОЧНОЕ ВРЕМЯ ВЫЛЕТА · UTC</span><b>${when(f.first_seen)}</b></div><div><span>ОТМЕНА ИЛИ ЗАДЕРЖКА ОТ 15 МИН</span><b>${Math.round(f.disruption_probability*100)}%</b></div><div><span>ВЕРОЯТНОСТЬ ОТМЕНЫ</span><b>${f.cancellation_probability==null?'Нет оценки':Math.round(f.cancellation_probability*100)+'%'}</b></div><div><span>УСЛОВИЯ ВЫЛЕТА</span><b>${esc(flightConditions(f.origin_icao,f.origin_factors))}</b></div><div><span>УСЛОВИЯ ПРИЛЁТА</span><b>${esc(flightConditions(f.dest_icao,f.destination_factors))}</b></div><div><span>РАСЧЁТ · UTC</span><b>${when(f.scored_at)}</b></div></div>`;
}
function render() {
  $('notice').hidden=!data.error;$('notice').textContent=data.error||'';
  $('snapshot').textContent=data.snapshot?`${data.snapshot.slice(11,16)} UTC`:'—';$('snapshot').title=data.snapshot||'';
  drawAirports();if(selected){showAirport();loadWeather(selected);loadPredictions(selected);}
}
async function refresh(){try{const response=await fetch('/api/dashboard',{cache:'no-store'});if(!response.ok)throw Error();data=await response.json();render()}catch(_){$('notice').hidden=false;$('notice').textContent='Не удалось загрузить данные. Проверьте, запущен ли сервер.';}}
$('search').addEventListener('input',renderFlights);
function clock(){ $('clock').textContent=new Date().toISOString().slice(11,16)+' UTC'; }clock();setInterval(clock,30000);refresh();setInterval(refresh,60000);
