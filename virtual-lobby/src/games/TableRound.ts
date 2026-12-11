// The desktop host executes the bundled, versioned table graph. Dice and scoring stay in Yahtzee.
import definition from '../../../shared/composition/table.json' with {type:'json'};
import contracts from '../../../shared/composition/contracts.json' with {type:'json'};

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
export function expectedSession(round:Round) {
  if(round.version!==version)throw Error('Unsupported saved table definition');
  return round.result ? undefined : round.env[steps[round.pc].provider_input].id;
}
export function recordMove(round:Round, session:string, id:string):Round {
  if(expectedSession(round)!==session)throw Error('Unexpected turn session');
  const step=steps[round.pc], args=select(round.env,step.args);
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
