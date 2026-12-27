import React, {useCallback, useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {api, post, getToken, setToken} from './api';
import Review from './Review';
import {money, title, editable, Badge, Empty, DataTable} from './ui';
import './style.css';

function Login({onLogin}) {
  const [error,setError]=useState(''), [busy,setBusy]=useState(false);
  async function submit(e) {
    e.preventDefault();setBusy(true);setError('');
    try {const user=await post('/auth/login',Object.fromEntries(new FormData(e.currentTarget)));setToken(user.csrf_token);onLogin(user);}
    catch(err){setError(err.message);}finally{setBusy(false);}
  }
  return <main className="login"><section className="login-brand">
    <div className="brand"><span className="brand-mark">✦</span> Starr ClaimLens</div>
    <div><p className="eyebrow">STARR HEALTH</p><h1>Claims settled with evidence.</h1>
      <p>Review source documents, policy clauses and calculation trails in one workbench.</p>
      <div className="login-tiles">{[['On-server OCR','Read scans and photos'],['Cited decisions','Trace policy deductions'],['Risk signals','Review consistency flags'],['Audit history','Track officer actions']].map(([a,b])=><div key={a}><strong>{a}</strong><small>{b}</small></div>)}</div>
    </div><small>Officer workbench · Secure session</small>
  </section><section className="login-form"><form onSubmit={submit}><h2>Welcome back</h2><p className="muted">Sign in to open your claims queue.</p>
    <label>Username<input name="username" autoComplete="username" required/></label>
    <label>Password<input name="password" type="password" autoComplete="current-password" required/></label>
    {error&&<p role="alert" className="error">{error}</p>}<button disabled={busy}>{busy?'Signing in…':'Sign in'}</button>
    <small>CSRF protected · Local workstation</small></form></section></main>;
}

function Sidebar({user,view,go,filter,choose,logout}) {
  return <aside className="sidebar"><div className="brand"><span className="brand-mark">✦</span><div>Starr ClaimLens<small>Officer workbench</small></div></div>
    <p className="nav-label">Workspace</p><nav>
      <button className={view==='queue'&&filter!=='needs_review'?'active':''} onClick={()=>{choose('');go('queue');}}>Claims queue</button>
      <button className={view==='queue'&&filter==='needs_review'?'active':''} onClick={()=>{choose('needs_review');go('queue');}}>Needs review</button>
      <button className={view==='metrics'?'active':''} onClick={()=>go('metrics')}>Queue insights</button>
    </nav><p className="nav-label">System</p><nav>
      {[['core','Core system'],['policies','Policy library'],['health','Health & API']].map(([v,l])=><button key={v} className={view===v?'active':''} onClick={()=>go(v)}>{l}</button>)}
    </nav><div className="sidebar-foot"><div className="avatar">{user.username.slice(0,2).toUpperCase()}</div><div><strong>{user.username}</strong><small>{title(user.role)}</small></div></div>
    <button className="signout" onClick={logout}>Sign out</button>
  </aside>;
}

const buckets=[['','Total claims','All local claims'],['pending','Pending','Queued or processing'],['stuck','Stuck / failed','Needs attention'],['needs_review','Needs review','Flags or low confidence'],['ready','Ready / decided','Clean or completed']];
function Overview({claims,filter,choose}) {
  const count=k=>!k?claims.length:k==='ready'?claims.filter(c=>['ready','decided'].includes(c.bucket)).length:claims.filter(c=>c.bucket===k).length;
  return <section className="overview" aria-label="Queue overview">{buckets.map(([k,l,sub])=><button key={k} className={'metric-card '+(filter===k?'active':'')} onClick={()=>choose(k)}>
    <span><i className={'dot '+(k||'all')}/>{l}</span><strong>{count(k)}</strong><small>{sub}</small>
  </button>)}</section>;
}
function Insights({claims,core}) {
  const billed=claims.reduce((a,c)=>a+(Number(c.total_billed)||0),0), payable=claims.reduce((a,c)=>a+(Number(c.payable_amount)||0),0);
  const flags={};claims.forEach(c=>(c.flag_types||[]).forEach(f=>{flags[f]=(flags[f]||0)+1;}));
  const pct=billed?Math.min(100,payable/billed*100):0;
  return <section className="insights">
    <article className="panel"><h3>Claim exposure</h3><strong className="big-number">{money(payable)}</strong>
      <div className="bar-row"><span>Claimed</span><div className="track"><i style={{width:billed?'100%':'0%'}}/></div><small>{money(billed)}</small></div>
      <div className="bar-row"><span>Payable</span><div className="track"><i className="teal" style={{width:pct+'%'}}/></div><small>{money(payable)}</small></div></article>
    <article className="panel"><h3>Exception flags</h3>{Object.keys(flags).length?Object.entries(flags).sort((a,b)=>b[1]-a[1]).slice(0,5).map(([f,n])=><div className="kv" key={f}><span>{title(f)}</span><strong>{n}</strong></div>):<p className="muted">No exception flags recorded.</p>}</article>
    <article className="panel"><h3>Core system / SOAP</h3><span className="badge">{core?.mode==='mock'?'Simulated core':core?.mode||'Unavailable'}</span>
      {[['Policies found',core?.policies_found],['Accepted',core?.accepted],['Pending',core?.pending],['Failed',core?.failed],['Discrepancies',core?.discrepancies]].map(([l,v])=><div className="kv" key={l}><span>{l}</span><strong>{v??'—'}</strong></div>)}</article>
  </section>;
}

function Queue({claims,selected,onSelect,filter,choose}) {
  const [search,setSearch]=useState(''),[status,setStatus]=useState(''),[sort,setSort]=useState('oldest');
  const rows=claims.filter(c=>(!filter||(filter==='ready'?['ready','decided'].includes(c.bucket):c.bucket===filter))&&(!status||c.status===status)&&
    [c.claim_id,c.policy_number,c.patient_name,c.diagnosis,c.hospital].some(v=>String(v||'').toLowerCase().includes(search.toLowerCase())));
  if(sort==='newest')rows.reverse();
  return <section className="panel queue"><div className="section-head"><h2>Claim queue</h2><small>{rows.length} of {claims.length} claims</small></div>
    <div className="queue-filters"><input type="search" aria-label="Search claims" placeholder="Search claim, policy or patient" value={search} onChange={e=>setSearch(e.target.value)}/>
      <select aria-label="Status" value={status} onChange={e=>setStatus(e.target.value)}><option value="">All statuses</option>{['queued','processing','ready','review','awaiting_resubmission','decided','failed'].map(x=><option key={x} value={x}>{title(x)}</option>)}</select>
      <select aria-label="Sort" value={sort} onChange={e=>setSort(e.target.value)}><option value="oldest">Oldest first</option><option value="newest">Newest first</option></select>
      {filter&&<button className="secondary" onClick={()=>choose('')}>Clear {title(filter)}</button>}
    </div>
    <div className="table-wrap"><table><thead><tr><th>Claim & patient</th><th>Treatment</th><th>Recommendation</th><th>Signals</th><th>Status</th></tr></thead>
      <tbody>{rows.map(c=><tr key={c.claim_id} className={selected===c.claim_id?'selected':''} onClick={()=>onSelect(c.claim_id)}>
        <td><div className="claim-identity"><button className="link" onClick={()=>onSelect(c.claim_id)}>{c.claim_id}</button><span> - </span><strong className="claim-patient">{c.patient_name||'Patient unavailable'}</strong></div><small><strong className="claim-age">Age {c.member_age??'unknown'}</strong></small><small>{c.policy_number}</small></td>
        <td><strong className="claim-treatment">{c.diagnosis||'Treatment unavailable'}</strong><small>{c.hospital||''}</small></td><td><Badge value={c.decision}/><small>{money(c.payable_amount)}</small></td>
        <td>{c.flag_count?<span className="badge needs_review">{c.flag_count} flag(s)</span>:<span className="muted">—</span>}{c.is_stuck&&<small>Stuck</small>}</td>
        <td><Badge value={c.status}/></td></tr>)}</tbody></table>{!rows.length&&<Empty>No claims match this view.</Empty>}</div>
  </section>;
}

function Upload({onClose,onDone,onError}) {
  const [busy,setBusy]=useState(false);
  async function submit(e){e.preventDefault();setBusy(true);try{const result=await post('/workbench/claims/upload',new FormData(e.currentTarget));onDone(result.claim_id);onClose();}catch(err){onError(err.message);}finally{setBusy(false);}}
  return <div className="modal-backdrop" onClick={onClose}><section className="panel modal" role="dialog" aria-modal="true" aria-label="New claim" onClick={e=>e.stopPropagation()}>
    <div className="section-head"><h2>New claim settlement</h2><button className="secondary" onClick={onClose}>Close</button></div>
    <form className="form-grid" onSubmit={submit}><label>Claim ID<input name="claim_id" required/></label><label>Policy number<input name="policy_number" required/></label>
      <label>Source documents<input name="files" type="file" accept=".pdf,.jpg,.jpeg,.png" multiple required/></label><button disabled={busy}>{busy?'Processing…':'Upload & process'}</button></form>
  </section></div>;
}

function SystemView({view,user,onError,claims,core}) {
  const [data,setData]=useState(null),[policies,setPolicies]=useState([]);
  useEffect(()=>{let live=true;const path={metrics:'/workbench/metrics',core:'/workbench/core/status',health:'/healthz',policies:'/workbench/policies'}[view];
    if(path)api(path).then(d=>{if(live){setData(d);if(view==='policies')setPolicies(d);}}).catch(e=>onError(e.message));return()=>{live=false;};},[view,onError]);
  async function upload(e){e.preventDefault();const form=e.currentTarget;try{await post('/workbench/policies/upload',new FormData(form));form.reset();setPolicies(await api('/workbench/policies'));}catch(err){onError(err.message);}}
  if(view==='metrics')return <><Insights claims={claims} core={core}/><section className="panel"><h2>Processing metrics</h2>
    {data&&<DataTable headers={['Metric','Value']} rows={[['Recommendations',data.sample_count],['Median intake seconds',data.intake_to_recommendation_seconds?.median],['P90 intake seconds',data.intake_to_recommendation_seconds?.p90],['Median officer wait',data.recommendation_to_first_officer_action_seconds?.median]]}/>}</section></>;
  if(view==='policies')return <section className="panel"><h2>Policy library</h2><DataTable headers={['Policy ID','Document']} rows={policies.map(p=>[p.id,p.filename])}/>
    {editable(user)&&<form className="form-grid" onSubmit={upload}><label>Policy PDF<input type="file" name="file" accept=".pdf" required/></label><button>Upload PDF</button></form>}</section>;
  return <section className="panel"><h2>{view==='core'?'Core system status':'Service health'}</h2>{data?<DataTable headers={['Property','Value']} rows={Object.entries(data).map(([k,v])=>[title(k),typeof v==='object'?JSON.stringify(v):String(v)])}/>:<Empty>Loading status…</Empty>}
    {view==='health'&&<a href="/backend/docs" target="_blank" rel="noreferrer">Open API documentation ↗</a>}</section>;
}

function App() {
  const [user,setUser]=useState(null),[checking,setChecking]=useState(true),[claims,setClaims]=useState([]),[core,setCore]=useState(null);
  const [selected,setSelected]=useState(''),[filter,setFilter]=useState(''),[error,setError]=useState(''),[upload,setUpload]=useState(false);
  const [route,setRoute]=useState(()=>window.location.hash.slice(1)||'queue');
  const go=useCallback(r=>{window.location.hash=r;setRoute(r);},[]);
  useEffect(()=>{const change=()=>setRoute(window.location.hash.slice(1)||'queue');window.addEventListener('hashchange',change);return()=>window.removeEventListener('hashchange',change);},[]);
  useEffect(()=>{if(!getToken()){setChecking(false);return;}api('/auth/session').then(setUser).catch(()=>setToken(null)).finally(()=>setChecking(false));},[]);
  const refresh=useCallback(()=>{api('/workbench/queue').then(setClaims).catch(e=>setError(e.message));api('/workbench/core/status').then(setCore).catch(()=>{});},[]);
  useEffect(()=>{if(!user)return;refresh();const timer=setInterval(refresh,15000);return()=>clearInterval(timer);},[user,refresh]);
  async function logout(){try{await post('/auth/logout');setToken(null);setUser(null);setClaims([]);setSelected('');setError('');go('queue');}catch(e){setError(e.message);}}
  const fullId=route.startsWith('claims/')?decodeURIComponent(route.slice(7)):null;
  const view=fullId?'claim':['queue','metrics','core','policies','health'].includes(route)?route:'queue';
  if(checking)return <p>Loading…</p>;
  if(!user)return <Login onLogin={setUser}/>;
  return <div className="app-shell"><Sidebar user={user} view={view} go={go} filter={filter} choose={setFilter} logout={logout}/>
    <main className="workspace">
      {error&&<div role="alert" className="error section-head">{error}<button className="secondary" onClick={()=>setError('')}>Dismiss</button></div>}
      {view==='queue'?<>
        <div className="section-head page-head"><div><p className="eyebrow">CLAIMS OPERATIONS</p><h1>Officer workbench</h1><p className="muted">Review recommendations and supporting evidence.</p></div>
          <div className="inline"><button className="secondary" onClick={refresh}>Refresh</button>{editable(user)&&<button onClick={()=>setUpload(true)}>+ New claim</button>}</div></div>
        <Overview claims={claims} filter={filter} choose={setFilter}/><Insights claims={claims} core={core}/>
        <div className={'split-layout '+(selected?'has-selection':'')}><Queue claims={claims} selected={selected} onSelect={setSelected} filter={filter} choose={setFilter}/>
          <aside className="detail-panel">{selected?<><button className="close-detail secondary" onClick={()=>setSelected('')}>Close review</button><Review key={selected} id={selected} user={user} full={false} onFull={()=>go('claims/'+encodeURIComponent(selected))} onChanged={refresh} onError={setError}/></>:<section className="panel"><h2>Claim review</h2><Empty>Select a claim to see its recommendation, documents and policy backing.</Empty></section>}</aside>
        </div>
      </>:view==='claim'?<><button className="secondary back" onClick={()=>{setSelected(fullId);go('queue');}}>← Back to queue</button>
        <Review key={fullId} id={fullId} user={user} full onChanged={refresh} onError={setError}/></>:<>
        <div className="page-head"><p className="eyebrow">WORKSPACE</p><h1>{title(view)}</h1></div>
        <SystemView key={view} view={view} user={user} onError={setError} claims={claims} core={core}/></>}
      {upload&&<Upload onClose={()=>setUpload(false)} onError={setError} onDone={id=>{refresh();setSelected(id);}}/>}
    </main></div>;
}
createRoot(document.getElementById('root')).render(<App/>);
