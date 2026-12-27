import React from 'react';
export const money=v=>v==null?'—':new Intl.NumberFormat('en-IN',{style:'currency',currency:'INR',maximumFractionDigits:2}).format(Number(v));
export const title=v=>String(v||'').replaceAll('_',' ').replace(/\b\w/g,x=>x.toUpperCase());
export const editable=u=>['officer','senior_officer','admin'].includes(u?.role);
export const senior=u=>['senior_officer','admin'].includes(u?.role);
export function Badge({value}){return <span className={'badge '+String(value||'').replaceAll(' ','_')}>{title(value)||'Pending'}</span>;}
export function Empty({children}){return <p className="empty">{children}</p>;}
export function DataTable({headers,rows}){return rows.length?<div className="table-wrap"><table><thead><tr>{headers.map(h=><th key={h}>{h}</th>)}</tr></thead><tbody>{rows.map((r,i)=><tr key={i}>{r.map((v,j)=><td key={j}>{v??'—'}</td>)}</tr>)}</tbody></table></div>:<Empty>No records available.</Empty>;}
