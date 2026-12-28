import React, {useCallback, useEffect, useState} from 'react';
import {api, post, claimPath, fileUrl} from './api';
import {money, title, editable, senior, Badge, DataTable, Empty} from './ui';

const tabs = [['overview','Overview & audit'],['sources','Source docs & OCR'],['lines','Bill lines'],['policy','Policy backing'],['notice','Notice EN / HI'],['trace','Analysis trace']];
const citationLabel = citation => {
  if (typeof citation === 'string' || typeof citation === 'number') return String(citation);
  if (!citation || typeof citation !== 'object') return '—';
  return [citation.document, citation.page != null ? `p. ${citation.page}` : '', citation.section]
    .filter(Boolean).join(' · ') || citation.quote || '—';
};
function calculationRationale(step, allSteps, index) {
  const input=step.inputs||{}, amount=step.output, billed=input.billed;
  const rule=step.rule_id;
  if(rule==='exclusion')return `Excluded line (${title(input.category||'bill item')}): billed ${money(billed)}; payable set to ${money(amount)} under the exclusion rule.`;
  if(rule==='room_rent_proportion')return `Room entitlement adjustment: ${money(billed)} × ${(Number(input.ratio||0)*100).toFixed(2)}% = ${money(amount)}.`;
  if(rule==='sub_limit')return `Sub-limit applied: eligible amount ${money(input.before_cap)} capped at ${money(input.cap)}; result ${money(amount)}.`;
  if(rule==='waiting_period')return `Waiting-period rule applied: ${money(input.before_waiting)} reduced to ${money(amount)}.`;
  if(rule==='copay')return `Co-pay of ${input.percent}% applied to ${money(input.allowed)}; result ${money(amount)}.`;
  if(rule==='network_copay')return `Network co-pay adjustment applied to ${money(input.allowed)}; result ${money(amount)}.`;
  if(rule==='sum_insured_cap')return `Available sum insured capped the eligible total from ${money(input.before_cap)} to ${money(amount)}.`;
  if(rule==='line_payable'){
    const prior=allSteps.slice(0,index).filter(item=>item.line_description===step.line_description&&item.rule_id!=='line_payable');
    const adjustment=prior.length?` Adjustments recorded above: ${prior.map(item=>title(item.rule_id)).join(', ')}.`:' No line-level reduction was recorded.';
    return `${title(input.category||'bill item')} line: billed ${money(billed)}; final payable ${money(amount)}.${adjustment}`;
  }
  return `${title(rule||'Policy rule')} applied to ${step.line_description||'this claim'}; result ${money(amount)}.`;
}
function ExecutiveText({text, claim, context}) {
  const fields=claim.result?.fields||{};
  const values=[fields.patient_name,fields.diagnosis,context.hospital,context.plan_name,context.procedure]
    .filter(value=>typeof value==='string'&&value.trim()).map(value=>value.trim());
  const escape=value=>value.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
  const valuePattern=values.length?values.map(escape).join('|'):'(?!)';
  const pattern=new RegExp(`(Recommendation\\s*:\\s*[^.\\n]+\\.?|Verification\\s*:|Procedure\\s*:\\s*[^;,.\\n]+|${valuePattern})`,'gi');
  const emphasized=new Set(values.map(value=>value.toLocaleLowerCase()));
  return <>{String(text).split(pattern).map((part,index)=>{
    const key=part.toLocaleLowerCase();
    const strong=emphasized.has(key)||/^(Recommendation\s*:|Recommendation\s*:\s*[^.\n]+\.?|Verification\s*:|Procedure\s*:\s*[^;,.\n]+)$/i.test(part);
    return strong?<strong key={index}>{part}</strong>:<React.Fragment key={index}>{part}</React.Fragment>;
  })}</>;
}
export default function Review({id,user,full,onFull,onChanged,onError}) {
  const [claim,setClaim]=useState(null), [tab,setTab]=useState('overview'), [busy,setBusy]=useState(false);
  const [traceSpans,setTraceSpans]=useState([]);
  const [action,setAction]=useState('query'), [reason,setReason]=useState(''), [override,setOverride]=useState('approve'), [amount,setAmount]=useState('');
  const [lang,setLang]=useState('en'), [chat,setChat]=useState([]), [question,setQuestion]=useState(''), [chatOpen,setChatOpen]=useState(false);
  const [reconciliation,setReconciliation]=useState(null), [summaryStatus,setSummaryStatus]=useState('');
  const load=useCallback(async()=>setClaim(await api(claimPath(id))),[id]);
  const loadTrace=useCallback(async()=>setTraceSpans((await api(claimPath(id)+'/trace')).spans||[]),[id]);
  useEffect(()=>{load().catch(e=>onError(e.message));},[load,onError]);
  useEffect(()=>{loadTrace().catch(()=>{});},[loadTrace]);
  useEffect(()=>{
    const timer=setInterval(()=>{load().catch(()=>{});loadTrace().catch(()=>{});},5000);
    return ()=>clearInterval(timer);
  },[load,loadTrace]);
  async function run(path,body={}) {
    setBusy(true);
    try {
      const data=path==='/reconciliation'?await api(claimPath(id)+path):await post(claimPath(id)+path,body);
      if(path!=='/chat'){await load();onChanged();}
      return data;
    } catch(e){onError(e.message);return null;} finally{setBusy(false);}
  }
  async function submitAction(e) {
    e.preventDefault();
    if((action==='approve'||(action==='override'&&['approve','partial'].includes(override)))&&!window.confirm('Submit this payment decision to the core system?'))return;
    const body={action,reason};
    if(action==='override'){body.decision=override;if(amount)body.payable_amount=amount;}
    if(await run('/actions',body)){setReason('');setAmount('');}
  }
  async function ask(e,q=question) {
    e?.preventDefault(); if(!q.trim())return;
    setQuestion('');
    const history=chat.slice(-6).flatMap(turn=>[
      {role:'user',text:turn.q.slice(0,2000)},
      {role:'assistant',text:String(turn.a?.answer||turn.a||'').slice(0,2000)}
    ]);
    const data=await run('/chat',{question:q,language:'auto',history});
    if(data)setChat(v=>[...v,{q,a:data}]);
  }
  if(!claim)return <section className="panel"><Empty>Loading claim…</Empty></section>;
  const d=claim.details||{}, r=claim.result||{}, ctx=d.policy_context||{}, docs=claim.document_diagnostics||[], policy=d.policy||{};
  const fields=Object.entries(d.fields||{}), steps=d.calculation_steps||[], flags=d.flags||[];
  const noticeEvaluation=d.llm_handoff?.llm_result||null;
  const noticeEvaluationStatus=noticeEvaluation?.status==='ok'?'passed':noticeEvaluation?.status==='rejected'?'failed':'not_evaluated';
  const noticeChecksRun=['ok','rejected'].includes(noticeEvaluation?.status)?5:0;
  const correctnessJudge=d.correctness_evaluation||null;
  const scores=fields.map(([,f])=>f.confidence).filter(x=>typeof x==='number');
  const confidence=scores.length?Math.round(scores.reduce((a,b)=>a+b,0)/scores.length*100):null;
  const canEdit=editable(user)&&['ready','awaiting_resubmission'].includes(claim.status);
  const notice=claim.narrative?.notice?.[lang]?.paragraphs||[];
  const summary=<>
    {claim.narrative?.executive?.paragraphs?.length>0&&<div className="callout"><h3>Executive summary</h3>{claim.narrative.executive.paragraphs.map((p,i)=><p key={i}><ExecutiveText text={p} claim={claim} context={ctx}/></p>)}</div>}
    <div className="callout">
      <div className="section-head"><h3>Correctness evaluation</h3><Badge>{title(correctnessJudge?.status||'not_evaluated')}</Badge></div>
      {correctnessJudge?.status==='evaluated'?<>
        <p><strong>LLM judge score: {correctnessJudge.overall_score}/100 · {title(correctnessJudge.verdict)}</strong></p>
        <DataTable headers={['Evaluation dimension','Score']} rows={[
          ['Decision consistency',`${correctnessJudge.decision_consistency_score}/100`],
          ['Evidence grounding',`${correctnessJudge.evidence_grounding_score}/100`],
          ['System prompt adherence',`${correctnessJudge.system_prompt_adherence_score}/100`],
        ]}/>
        <small>Candidate assessed: {title(correctnessJudge.candidate_type)}</small>
        {correctnessJudge.rationale&&<p>{correctnessJudge.rationale}</p>}
        {correctnessJudge.issues?.length>0&&<ul>{correctnessJudge.issues.map((issue,i)=><li key={i}>{issue}</li>)}</ul>}
        <p className="muted">Advisory model evaluation. It does not change the deterministic recommendation.</p>
      </>:<p>LLM judge not evaluated: {correctnessJudge?.reason||'No judge result was recorded.'}</p>}
      <details><summary>Deterministic notice validator: {title(noticeEvaluationStatus)}</summary>
        {noticeEvaluationStatus==='passed'?<><p>{noticeChecksRun}/{noticeChecksRun} core notice checks passed.</p><ul>
        <li>Decision matches the deterministic result</li>
        <li>Payable amount matches the deterministic result</li>
        <li>Reason codes match the deterministic result</li>
        <li>No unsupported numeric claims</li>
        <li>No unsupported reason codes</li>
        </ul></>:<p>{noticeEvaluation?.error||'No validated AI notice was available.'}{noticeEvaluation?.diagnostic?` · provider: ${noticeEvaluation.diagnostic}`:''}</p>}
      </details>
    </div>
      {claim.status==='failed'&&<div className="error"><strong>Claim processing failed</strong><p>{claim.error_code||'PIPELINE_FAILED'}</p></div>}
      <h3>Decision reasons</h3>
    {(d.reason_codes||[]).length?<ul className="reason-list">{d.reason_codes.map(c=><li key={c}>{claim.reason_labels?.[c]||title(c)}</li>)}</ul>:<Empty>No reasons recorded.</Empty>}
    <h3>Calculation trail</h3>
    <DataTable headers={['Rule / line','Amount','Rationale','Policy citation'] } rows={steps.map((s,i)=>{
      const ref=s.clause_ref||{};
      return [<div key={i}><strong>{s.line_description||title(s.rule_id)}</strong><small>{title(s.rule_id)}</small></div>,money(s.output),calculationRationale(s,steps,i),ref.section?<div><a href={fileUrl(policy.wording_url)+`#page=${ref.page||1}`} target="_blank" rel="noreferrer">Clause {ref.section} · p. {ref.page||1} · Open PDF</a>{ref.quote&&<details><summary>Quoted wording</summary><small className="clause-quote">“{ref.quote}”</small></details>}</div>:citationLabel(ref)];
    })}/>
  </>;
  const fieldPanel=<><h3>Extracted fields & confidence</h3>
    <div className="field-list">{fields.map(([name,field])=><Field key={name} name={name} field={field} claimId={id} canEdit={canEdit} busy={busy} run={run}/>)}</div></>;
  const sourcePanel=<><h3>Source documents & OCR</h3>
    {docs.length?docs.map(doc=><article className="document-card" key={doc.file_id}>
      <div className="section-head"><strong>{doc.doc_name}</strong><a href={fileUrl(doc.source_url)} target="_blank" rel="noreferrer">Open source ↗</a></div>
      <p className="muted">{title(doc.classification)} · {doc.doc_type} · {doc.page_count} page(s)</p>
      <div className="doc-meta"><span>{doc.extractor_used}</span><span>{doc.overall_score==null?'Not scored':Math.round(doc.overall_score*100)+'% confidence'}</span></div>
      <div className={doc.prompt_injection?.status==='review'?'warning':'callout'}><strong>Prompt injection scan: {doc.prompt_injection?.status==='review'?'Review needed':'No indicators found'}</strong>
        {doc.prompt_injection?.status==='review'&&<p>{doc.prompt_injection.findings.map(f=>`Page ${f.page}: ${f.codes.map(title).join(', ')}`).join(' · ')}. Treat the OCR as untrusted and verify the page.</p>}
        <small>{doc.prompt_injection?.pages_scanned||0} page(s) scanned. This pattern check can miss indirect or unusual attacks.</small>
      </div>
      <details><summary>Extraction diagnostics</summary><p>{doc.quality_rationale?.routing_reason}</p>
        <DataTable headers={['Page','Confidence']} rows={(doc.quality_rationale?.page_scores||[]).map(p=>[p.page,p.score==null?'Not scored':Math.round(p.score*100)+'%'])}/>
        <p>{doc.quality_rationale?.agent_recommendation}</p>
      </details></article>):<Empty>No source documents recorded.</Empty>}
    {canEdit&&<form className="form-grid" onSubmit={e=>{e.preventDefault();run('/files/upload',new FormData(e.currentTarget));}}>
      <label>Add evidence<input type="file" name="files" multiple accept=".pdf,.jpg,.jpeg,.png" required/></label><button disabled={busy}>Upload & re-evaluate</button></form>}
  </>;
  const policyPanel=<><h3>Policy backing</h3>
    {policy.wording_url&&<a className="wording-link" href={fileUrl(policy.wording_url)} target="_blank" rel="noreferrer">Open original policy wording · {title(policy.plan)} {policy.version} ↗</a>}
    <DataTable headers={['Policy detail','Value']} rows={[
      ['Policy number',claim.policy_number],['Plan',ctx.plan_name||policy.plan_name||'—'],['Version',policy.version||'—'],
      ['Start date',ctx.policy_start_date||'—'],['Sum insured',money(ctx.sum_insured)],['Hospital',ctx.hospital||'—'],
      ['Network',ctx.network_status==null?'Unknown':ctx.network_status?'Network':'Non-network'],['Network source',title(ctx.network_status_source)||'—']
    ]}/>
    <h3>Clause citations</h3>{(policy.citations||[]).map((c,i)=><article className="document-card" key={i}><strong>{citationLabel(c.section||c.clause||c.rule_id)||'Clause'}</strong><p>{typeof c.quote==='string'?c.quote:typeof c.text==='string'?c.text:JSON.stringify(c)}</p></article>)}
    {canEdit&&<><form className="form-grid" onSubmit={e=>{e.preventDefault();run('/policy',new FormData(e.currentTarget));}}>
      <label>Assigned policy number<input name="policy_number" defaultValue={claim.policy_number} required/></label><button disabled={busy}>Apply policy & re-evaluate</button></form>
      {ctx.network_status==null&&<form className="form-grid" onSubmit={e=>{e.preventDefault();const f=new FormData(e.currentTarget);run('/network-status',{network:f.get('network')==='true',reason:f.get('reason')});}}>
        <label>Hospital network status<select name="network"><option value="true">Network</option><option value="false">Non-network</option></select></label>
        <label>Verification reason<input name="reason" required/></label><button disabled={busy}>Save & re-evaluate</button></form>}</>}
  </>;
  const actions=canEdit||(senior(user)&&claim.status==='decided')?<section className="panel"><h3>Officer actions</h3>
    <form className="form-grid" onSubmit={submitAction}><label>Action<select value={action} onChange={e=>setAction(e.target.value)}>
      {(claim.status==='decided'?['override']:['query','approve','reject','request_resubmission',...(senior(user)?['override']:[])]).map(a=><option key={a} value={a}>{title(a)}</option>)}</select></label>
      {(action==='override'||claim.status==='decided')&&<><label>Decision<select value={override} onChange={e=>setOverride(e.target.value)}>{['approve','partial','reject','query'].map(a=><option key={a}>{a}</option>)}</select></label><label>Payable override<input type="number" min="0" step=".01" value={amount} onChange={e=>setAmount(e.target.value)}/></label></>}
      <label>Reason<textarea value={reason} onChange={e=>setReason(e.target.value)} required={['reject','override','request_resubmission'].includes(action)} placeholder="Record your review rationale"/></label>
      <button disabled={busy}>Submit action</button></form></section>:null;
  return <div className={full?'full-review':'compact-review'}>
    <section className="panel review-header"><div className="section-head"><div><p className="eyebrow">CLAIM REVIEW</p><h2>{id}</h2><p className="muted">Policy {claim.policy_number} · {r.fields?.patient_name||'Patient unavailable'}</p></div><div className="inline"><Badge value={claim.status}/><button className="secondary" onClick={()=>load().catch(e=>onError(e.message))}>Refresh claim</button></div></div>
      <div className="kpis"><div><small>Recommendation</small><strong>{title(r.decision)||'Pending'}</strong></div><div><small>Payable</small><strong>{money(r.payable_amount)}</strong></div>
        <div><small>Confidence</small><strong>{confidence==null?'Not scored':confidence+'%'}</strong></div><div><small>Flags</small><strong>{flags.length}</strong></div></div>
      <p className="muted">{title(r.claim_type||ctx.claim_type)} · {ctx.hospital||'Hospital unavailable'} · {ctx.network_status==null?'Network unknown':ctx.network_status?'Network':'Non-network'}</p>
      {!full&&<div className="inline"><button className="secondary" onClick={()=>run('/reevaluate')} disabled={busy||!canEdit}>Re-evaluate</button><button onClick={onFull}>Open full review</button></div>}
    </section>
    {full?<><div className="tabbar" role="tablist">{tabs.map(([key,label])=><button key={key} role="tab" aria-selected={tab===key} className={tab===key?'active':''} onClick={()=>setTab(key)}>{label}</button>)}</div>
      <section className="panel tab-content" role="tabpanel">
        {tab==='overview'&&<>{summary}{fieldPanel}<h3>Review flags</h3>{flags.length?flags.map((f,i)=><div className="warning" key={i}><strong>{title(f.check_id)}</strong><p>{f.detail||f.message||f.reason||''}</p></div>):<Empty>No active flags recorded.</Empty>}
          <h3>Audit history</h3><DataTable headers={['Time','Actor','Action']} rows={(claim.audit||[]).map(a=>[a.created_at,a.actor,title(a.action)])}/></>}
        {tab==='sources'&&sourcePanel}
        {tab==='lines'&&<><h3>Itemized bill lines</h3><DataTable headers={['Description','Category','Amount']} rows={(d.lines||[]).map(l=>[l.description,title(l.category),money(l.amount)])}/><p className="muted">Stated total {money(r.fields?.total_billed)}</p></>}
        {tab==='policy'&&policyPanel}
        {tab==='trace'&&<TraceView spans={traceSpans}/>}
        {tab==='notice'&&<><div className="inline"><button className={lang==='en'?'':'secondary'} onClick={()=>setLang('en')}>English</button><button className={lang==='hi'?'':'secondary'} onClick={()=>setLang('hi')}>हिंदी</button></div>
          <p className="muted">Source: {title(claim.narrative?.generation_source)}</p>{notice.map((p,i)=><p key={i}>{p}</p>)}</>}
      </section>
      <section className="panel inline"><button className="secondary" disabled={busy} onClick={async()=>setReconciliation(await run('/reconciliation'))}>Core reconciliation</button>
        <button className="secondary" disabled={busy} onClick={async()=>{const data=await run('/generate-summary');if(data)setSummaryStatus(data.status==='ok'?`Summary generated · Correctness ${data.correctness?.status||'not evaluated'}`:[data.error,data.diagnostic?`provider: ${data.diagnostic}`:'',`Correctness ${data.correctness?.status||'not evaluated'}`].filter(Boolean).join(' · ')||'Summary unavailable');}}>Generate summary</button>
        {summaryStatus&&<span role="status">{summaryStatus}</span>}{reconciliation&&<pre>{JSON.stringify(reconciliation,null,2)}</pre>}</section>
      {actions}
      <section className="panel"><button className="secondary" onClick={()=>setChatOpen(!chatOpen)}>{chatOpen?'Close':'Ask'} Claim Copilot</button>
        {chatOpen&&<><div className="inline chips">{['Policy details','Why is this claim held?','Bill lines','Source documents'].map(q=><button className="secondary" key={q} disabled={busy} onClick={()=>ask(null,q)}>{q}</button>)}</div>
          {chat.map((t,i)=><div className="chat" key={i}><strong>{t.q}</strong><p>{typeof t.a?.answer==='string'?t.a.answer:JSON.stringify(t.a?.answer||t.a)}</p>
            {t.a?.sections?.breakdown?.length>0&&<ul>{t.a.sections.breakdown.map((line,j)=><li key={j}>{typeof line==='string'?line:line.text||line.detail||JSON.stringify(line)}</li>)}</ul>}
            {t.a?.citations?.length>0&&<div className="inline">{t.a.citations.map((c,j)=><a key={j} href={c.file_id?fileUrl(claimPath(id)+'/files/'+c.file_id):undefined} target="_blank" rel="noreferrer">{c.label||c.filename||c.section||'Evidence'}{c.page?` · page ${c.page}`:''}</a>)}</div>}
            <small>Correctness: {t.a?.correctness?.status||'not evaluated'} · {t.a?.correctness?.method||'—'}</small>
            <small>{t.a?.mode==='llm'?`${t.a.provider||'Microsoft Foundry'} · ${t.a.model||''}`:`Offline grounded · ${t.a?.fallback_reason||'local'}`}</small></div>)}
          <form className="inline" onSubmit={ask}><input value={question} onChange={e=>setQuestion(e.target.value)} placeholder="Ask about this claim" required/><button disabled={busy}>Send</button></form></>}</section>
    </>:<>
      <div className="tabbar compact-tabs">{[['overview','Summary'],['sources','Source docs'],['policy','Policy review']].map(([k,l])=><button key={k} className={tab===k?'active':''} onClick={()=>setTab(k)}>{l}</button>)}</div>
      <section className="panel tab-content">{tab==='overview'?summary:tab==='sources'?sourcePanel:policyPanel}</section>
    </>}
  </div>;
}
const traceNames={
  'claim.api.intake':'Claim received by API',
  'claim.api.manual_upload':'Claim uploaded by officer',
  'claim.worker.process':'Worker processing',
  'claim.document.download':'Retrieve source document',
  'claim.document.extract_ocr':'Read and classify document',
  'claim.soap.submit_decision':'Send decision to core system',
  'claim.soap.get_claim_status':'Check core claim status',
  'claim.soap.get_policy':'Fetch policy from core system',
  'claim.policy.core_record':'Use core policy details',
  'claim.analysis':'Analyze claim',
  'claim.fact_extraction':'Extract claim facts',
  'claim.deterministic_adjudication':'Apply policy and calculate recommendation',
  'claim.document.prompt_injection_scan':'Scan evidence for prompt injection',
  'claim.ai.notice_validation':'Evaluate notice correctness',
  'claim.ai.chat_correctness':'Evaluate chat correctness',
  'claim.ai.summary_correctness':'Evaluate summary correctness',
  'claim.ai.correctness_judge':'Score response with LLM judge',
};
function traceDurationMs(span){return Math.max(0,(span.end_time_ns-span.start_time_ns)/1e6);}
function traceDuration(span){
  const ms=traceDurationMs(span);
  return ms<1000?`${Math.round(ms)} ms`:ms<60000?`${(ms/1000).toFixed(1)} sec`:`${(ms/60000).toFixed(1)} min`;
}
function traceDetails(attrs={}){
  const parts=[];
  if(attrs['claim.files.count']!=null)parts.push(`${attrs['claim.files.count']} file(s) submitted`);
  if(attrs['claim.network']!=null)parts.push(attrs['claim.network']?'Network hospital':'Non-network hospital');
  if(attrs['document.index']!=null)parts.push(`Document ${attrs['document.index']}`);
  if(attrs['document.source_host'])parts.push(`Source ${attrs['document.source_host']}`);
  if(attrs['document.media_type'])parts.push(attrs['document.media_type']);
  if(attrs['document.bytes']!=null)parts.push(`${Number(attrs['document.bytes']).toLocaleString()} bytes`);
  if(attrs['document.sha256_prefix'])parts.push(`SHA-256 ${attrs['document.sha256_prefix']}…`);
  if(attrs['document.classification'])parts.push(title(attrs['document.classification']));
  if(attrs['document.pages']!=null)parts.push(`${attrs['document.pages']} page(s)`);
  if(attrs['document.ocr.confidence.scored']===true&&attrs['document.ocr.confidence']!=null)parts.push(`OCR confidence ${Math.round(attrs['document.ocr.confidence']*100)}%`);
  else if(attrs['document.ocr.confidence.scored']===false)parts.push('OCR confidence not emitted by extractor');
  if(attrs['soap.operation'])parts.push(attrs['soap.operation']);
  if(attrs['soap.correlation_id'])parts.push(`Correlation ${attrs['soap.correlation_id']}`);
  if(attrs['soap.mode'])parts.push(attrs['soap.mode']==='mock'?'Mock SOAP':'Live SOAP');
  if(attrs['soap.attempt']!=null)parts.push(`Attempt ${attrs['soap.attempt']}`);
  if(attrs['soap.response.status'])parts.push(`Core status: ${attrs['soap.response.status']}`);
  if(attrs['soap.response.duplicate'])parts.push('Idempotent duplicate acknowledgement');
  if(attrs['policy.lookup_source'])parts.push(`Policy source: ${title(attrs['policy.lookup_source'])}`);
  if(attrs['policy.lookup_status'])parts.push(`Policy lookup: ${title(attrs['policy.lookup_status'])}`);
  if(attrs['policy.simulated']!=null)parts.push(attrs['policy.simulated']?'Simulated core data':'Live core data');
  if(attrs['policy.cache_age_seconds']!=null)parts.push(attrs['policy.cache_age_seconds']<0?'Cache age unknown':`Core data age ${Math.round(attrs['policy.cache_age_seconds']/60)} min`);
  if(attrs['claim.fields.extracted']!=null)parts.push(`${attrs['claim.fields.extracted']} fields extracted`);
  if(attrs['claim.extraction.issues']!=null)parts.push(`${attrs['claim.extraction.issues']} extraction issue(s)`);
  if(attrs['claim.decision'])parts.push(`Recommendation: ${title(attrs['claim.decision'])}`);
  if(attrs['claim.type'])parts.push(`Claim type: ${title(attrs['claim.type'])}`);
  if(attrs['claim.policy.version'])parts.push(`Policy version: ${attrs['claim.policy.version']}`);
  if(attrs['guardrail.status'])parts.push(`Prompt injection scan: ${attrs['guardrail.status']}`);
  if(attrs['guardrail.pages.scanned']!=null)parts.push(`${attrs['guardrail.pages.scanned']} page(s) scanned`);
  if(attrs['guardrail.pages.flagged']!=null)parts.push(`${attrs['guardrail.pages.flagged']} page(s) flagged`);
  if(attrs['correctness.status'])parts.push(`Correctness: ${attrs['correctness.status']}`);
  if(attrs['correctness.validator'])parts.push(`Validator: ${attrs['correctness.validator']}`);
  if(attrs['correctness.checks.passed']!=null&&attrs['correctness.checks.total']!=null)parts.push(`${attrs['correctness.checks.passed']}/${attrs['correctness.checks.total']} checks passed`);
  else if(attrs['correctness.checks.run']===0&&attrs['correctness.checks.total']!=null)parts.push(`0/${attrs['correctness.checks.total']} checks run`);
  if(attrs['correctness.llm_candidate'])parts.push(`AI candidate: ${attrs['correctness.llm_candidate']}`);
  if(attrs['correctness.judge.status'])parts.push(`Judge: ${attrs['correctness.judge.status']}`);
  if(attrs['correctness.judge.score']!=null)parts.push(`Judge score: ${attrs['correctness.judge.score']}/100`);
  if(attrs['correctness.judge.verdict'])parts.push(`Judge verdict: ${title(attrs['correctness.judge.verdict'])}`);
  if(attrs['correctness.judge.trace_spans']!=null)parts.push(`${attrs['correctness.judge.trace_spans']} trace spans supplied`);
  if(attrs['llm.status'])parts.push(`AI status: ${attrs['llm.status']}`);
  if(attrs['error.code'])parts.push(`Stopped at: ${attrs['error.code']}`);
  return parts.join(' · ');
}
function TraceView({spans}){
  if(!spans.length)return <><h3>How the analysis ran</h3><p className="muted">No trace has been recorded for this analysis. Re-evaluate the claim to capture its processing steps.</p></>;
  const sorted=[...spans].sort((a,b)=>a.start_time_ns-b.start_time_ns);
  const byId=new Map(sorted.map(span=>[span.span_id,span]));
  const depthOf=span=>{
    let depth=0,parent=span.parent_span_id;
    const seen=new Set();
    while(parent&&byId.has(parent)&&!seen.has(parent)&&depth<5){
      seen.add(parent);depth++;parent=byId.get(parent).parent_span_id;
    }
    return depth;
  };
  return <section className="trace-panel"><div className="section-head"><div><h3>How the analysis ran</h3><p className="muted">OpenTelemetry spans show the steps, order and time spent.</p></div><span className="badge">{sorted.length} steps</span></div>
    <ol className="trace-list">{sorted.map(span=>{
      const detail=traceDetails(span.attributes),failed=span.status==='error';
      const duration=traceDurationMs(span);
      return <li key={span.span_id} className={`trace-step ${failed?'error':'ok'}`} style={{'--trace-depth':depthOf(span)}}>
        <span className="trace-marker" aria-hidden="true"/><div className="trace-copy"><div className="section-head"><strong>{traceNames[span.name]||title(span.name.replaceAll('.','_'))}</strong><span className={`trace-status ${failed?'error':'ok'}`}>{failed?'Issue':'Complete'} · {traceDuration(span)}</span></div>
          {detail&&<small>{detail}</small>}<div className="trace-bar"><i style={{width:`${Math.max(4,Math.min(100,duration/100))}%`}}/></div>
        </div>
      </li>;
    })}</ol>
  </section>;
}
function Field({name,field,claimId,canEdit,busy,run}) {
  const [value,setValue]=useState(String(field.value??''));
  const source=field.source||{};
  return <div className="field-item"><div><strong>{title(name)}</strong><small>{field.provenance||'Source unknown'} · {field.confidence==null?'Not scored':Math.round(field.confidence*100)+'%'}</small></div>
    <small>{source.file_id?<>Page {source.page||'—'}{source.line?`, line ${source.line}`:''} · <a href={fileUrl(claimPath(claimId)+'/files/'+source.file_id)} target="_blank" rel="noreferrer">View source</a></>:'Evidence source not anchored'}</small>
    <input aria-label={title(name)} value={value} onChange={e=>setValue(e.target.value)} readOnly={!canEdit}/>
    {canEdit&&<div className="inline"><button className="secondary" disabled={busy} onClick={()=>run('/actions',{action:'accept_field',field:name})}>Accept</button>
      <button className="secondary" disabled={busy} onClick={()=>run('/actions',{action:'correct_field',field:name,value,reason:'Officer correction'})}>Save</button></div>}</div>;
}
