// The desktop host executes the bundled, versioned table graph. Dice and scoring stay in Yahtzee.
import definition from '../../../api/app/workflows/table.json' with {type:'json'};
import contracts from '../../../api/app/workflows/contracts.json' with {type:'json'};

import parent from '../../../api/app/workflows/table_parent.json' with {type:'json'};

const bundle = {protocol:1,entry:parent.implements, definitions:{
  [parent.implements]:parent,[definition.implements]:definition
}, contracts:{'PlayTable@1':contracts['PlayTable@1'],'PlayRound@1':contracts['PlayRound@1'],'TakeTurn@1':contracts['TakeTurn@1']}};
type ParentGraph = typeof parent;
export type Publication = {
  protocol:number; entry:string; digest:string;
  definitions: Record<string, ParentGraph | typeof definition>;
  contracts: Record<string, Signature>;
};
function canonical(value:unknown):string {
  if(Array.isArray(value))return '['+value.map(canonical).join(',')+']';
  if(value && typeof value==='object')return '{'+Object.entries(value).sort(([a],[b])=>a<b?-1:a>b?1:0)
    .map(([k,v])=>JSON.stringify(k)+':'+canonical(v)).join(',')+'}';
  return JSON.stringify(value);
}
async function hashBundle(body:unknown){
  const hash=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(canonical(body)));
  return Array.from(new Uint8Array(hash),n=>n.toString(16).padStart(2,'0')).join('');
}
export function supportedWorkflow(){return hashBundle(bundle);}

// This host can run a single invocation of its two-session round. Other
// capabilities require a host that actually implements their providers.
export async function acceptOffer(wire:Publication){
  const {digest,...body}=wire;
  const graph=wire.definitions[wire.entry] as ParentGraph;
  const step=parentStep(wire);
  const inputs=wire.contracts[wire.entry].inputs;
  const table=inputs.filter(field=>field[1]==='Table');
  const seats=inputs.filter(field=>field[1]==='Session');
  if(wire.protocol!==1 || Object.keys(graph.steps).length!==1 ||
     step.call!==definition.implements || step.provider!=='table_host' ||
     inputs.some(f=>f.length!==2) || inputs.length!==3 || table.length!==1 || seats.length!==2 ||
     step.args.table!==table[0][0] || step.args.red===step.args.blue || !seats.every(([name])=>name===step.args.red || name===step.args.blue) ||
     !step.on.finished?.return || !step.on.finished.values ||
     canonical(wire.definitions[definition.implements])!==canonical(definition) ||
     canonical(wire.contracts[definition.implements])!==canonical(contracts['PlayRound@1']) ||
     canonical(wire.contracts['TakeTurn@1'])!==canonical(contracts['TakeTurn@1']) ||
     await hashBundle(body)!==digest)throw Error('This host cannot run the published workflow.');
  return wire;
}

export function verifyPublication(wire:Publication|null|undefined, supported:string, offered?:Publication){
  if(!wire)return undefined;
  const {digest,...body}=wire;
  if(offered ? canonical(wire)!==canonical(offered) : digest!==supported || canonical(body)!==canonical(bundle))
    throw Error('Unsupported published workflow');
  return wire;
}

type Value = {type:string; id:string; indices:string[]};
type Scope = Record<string,Value>;
type Branch = {bind:Record<string,string>; next?:string; return?:string; values?:Record<string,string>};
type Step = {call:string; provider_input:string; args:Record<string,string>; on:Record<string,Branch>};
type Signature = {inputs:string[][]; outcomes:Record<string,string[][]>};
const catalog:Record<string,Signature> = contracts;
const steps:Record<string,Step> = definition.steps;
const version = JSON.stringify([definition, catalog[definition.implements], catalog['TakeTurn@1']]);
export type Round = {version:string; pc:string; env:Scope; result?:Scope};

function select(scope:Scope, names:Record<string,string>):Scope {
  return Object.fromEntries(Object.entries(names).map(([key,ref])=>[key,scope[ref]]));
}
function validate(fields:string[][], values:Scope, outer:Scope) {
  const scope={...outer};
  for(const [name,type,...refs] of fields){
    const v=values[name];
    if(!v?.id || v.type!==type || v.indices.length!==refs.length ||
        refs.some((ref,i)=>scope[ref]?.id!==v.indices[i]))throw Error('Invalid table evidence: '+name);
    scope[name]=v;
  }
}
export function beginRound(table:string, first:string, second:string):Round {
  const env:Scope={table:{type:'Table',id:table,indices:[]},red:{type:'Session',id:first,indices:[]},
    blue:{type:'Session',id:second,indices:[]}};
  validate(catalog[definition.implements].inputs,env,{});
  for(const [a,b] of definition.distinct)if(env[a].id===env[b].id)throw Error('Distinct turn sessions required');
  return {version,pc:definition.entry,env};
}
export type ParentRun = {id:string; digest:string; child:string; status:'waiting'|'finished'|'cancelled'; result?:Scope};
function parentStep(publication:Publication){
  const graph=publication.definitions[publication.entry] as typeof parent;
  return graph.steps[graph.entry as keyof typeof graph.steps];
}
export function roundSeatInputs(publication:Publication){
  const {red,blue}=parentStep(publication).args;
  return [red,blue];
}
export function invokeRound(publication:Publication, table:string, first:string, second:string, revision:number){
  const step=parentStep(publication);
  const round=beginRound(table,first,second);
  const child=publication.definitions[step.call] as typeof definition;
  round.pc=child.entry;
  const run:ParentRun={id:table+'/'+revision,digest:publication.digest,child:step.call,status:'waiting'};
  return {round,run};
}
export function finishParent(publication:Publication, run:ParentRun, round:Round):ParentRun {
  if(run.status!=='waiting' || !round.result || run.digest!==publication.digest || run.child!==parentStep(publication).call)throw Error('Unexpected child result');
  const step=parentStep(publication);
  const branch=step.on.finished;
  const inputs=Object.fromEntries(Object.entries(step.args).map(([field,name])=>[name,round.env[field]]));
  const env={...inputs,...Object.fromEntries(Object.entries(branch.bind).map(([key,ref])=>[ref,round.result![key]]))};
  const result=select(env,branch.values);
  validate(publication.contracts[publication.entry].outcomes[branch.return],result,env);
  return {...run,status:'finished',result};
}
function childSteps(publication?:Publication):Record<string,Step>{
  return publication ? (publication.definitions[parentStep(publication).call] as typeof definition).steps : steps;
}
export function expectedSession(round:Round, publication?:Publication) {
  if(round.version!==version)throw Error('Unsupported saved table definition');
  return round.result ? undefined : round.env[childSteps(publication)[round.pc].provider_input].id;
}
export function recordMove(round:Round, session:string, id:string, publication?:Publication):Round {
  if(expectedSession(round,publication)!==session)throw Error('Unexpected turn session');
  const step=childSteps(publication)[round.pc], args=select(round.env,step.args);
  const contract=catalog[step.call];
  validate(contract.inputs,args,{});
  const fields={move:{type:'Move',id,indices:[args.table.id,session]}};
  validate(contract.outcomes.played,fields,args);
  const branch=step.on.played;
  const env={...round.env,...Object.fromEntries(Object.entries(branch.bind).map(([key,ref])=>
    [ref,fields[key as keyof typeof fields]]))};
  if(branch.next)return {...round,env,pc:branch.next};
  const result=select(env,branch.values!);
  validate(catalog[definition.implements].outcomes[branch.return!],result,env);
  return {...round,env,result};
}
