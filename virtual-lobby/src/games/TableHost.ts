import {act, categories, newGame, render, skipSeat, type Tile, type Game} from './Yahtzee.ts';

import {beginRound, roundSeatInputs, expectedSession, recordMove, invokeRound, finishParent, type Publication, type ParentRun, type Round} from './TableRound.ts';

type Rider = {player:string; name:string; session?:string; workflow_input?:string};
type Car = {id:string; visit?:string; members:Rider[]; workflow_handlers?:Record<string,Record<string,string>>; workflow_sessions?:Record<string,string>};
type View = {player:string; car:string; previous:Tile[]; revision:number};
type Saved = {version:2; parent?:ParentRun; round?:Round; game:Game; order:string[]; results:Record<string,Game>};
const reconnectMs=30_000;

function publishedRiders(publication:Publication,car:Car){
  const members=car.members;
  if(!car.visit || members.length!==2 || !members.every(m=>m.session) ||
     members[0].session===members[1].session || members[0].player===members[1].player)return;
  const fields=publication.contracts[publication.entry].inputs.filter(([,type])=>type==='Session');
  const ordered:Rider[]=[];
  for(const input of roundSeatInputs(publication)){
    let rider:Rider|undefined;
    const bindings=car.workflow_sessions;
    if(bindings){
      rider=members.find(m=>m.session===bindings[input]);
      if(rider?.workflow_input && rider.workflow_input!==input)return;
    }else if(members.some(m=>m.workflow_input)){
      rider=members.find(m=>m.workflow_input===input);
    }else{
      // Early gateways sent seats in the declaration order without their input names.
      rider=members[fields.findIndex(([name])=>name===input)];
    }
    if(!rider || ordered.includes(rider))return;
    if(car.workflow_handlers && car.workflow_handlers['TakeTurn@1']?.[input]!==rider.session)return;
    ordered.push(rider);
  }
  return ordered;
}

export class TableHost {
  private game=newGame();
  private round?:Round;
  private parent?:ParentRun;
  private publication?:Publication;
  // The first car owns the table. Every other car keeps its arrival position.
  private order:string[]=[];
  private results=new Map<string,Game>();
  private views=new Map<string,View>();
  private grace=new Map<string,ReturnType<typeof setTimeout>>();
  private storageKey:string;
  private send:(msg:Record<string,unknown>)=>void;
  private status:(text:string,tiles:Tile[],absent?:{id:string;name:string})=>void;
  constructor(storageKey:string, send:TableHost['send'], status:TableHost['status'], publication?:Publication){
    this.publication=publication;
    this.storageKey=storageKey;this.send=send;this.status=status;
    try {
      const raw=localStorage.getItem(storageKey);
      if(raw){
        const saved=JSON.parse(raw);
        if(saved.version===2){
          const state=saved as Saved;
          this.parent=state.parent;this.round=state.round;this.game=state.game;this.order=state.order;this.results=new Map(Object.entries(state.results));
        }else if(saved.version===1 && saved.game.seats.length){
          // Earlier scorecards had one seat per car. Keep the original intact.
          localStorage.setItem(storageKey+':legacy',raw);
          if(saved.game.seats.length===1){
            this.game=saved.game;this.order=[this.game.seats[0].id];
          }
        }
      }
    }catch{}
    if(this.parent && this.parent.digest!==publication?.digest)throw Error('Restore the published workflow before resuming this game.');
    for(const id of [...this.order,...this.results.keys()])this.waitForReconnect(id);
    this.updateStatus();
  }
  dispose(){
    for(const timer of this.grace.values())clearTimeout(timer);
    this.grace.clear();
  }
  private clearGrace(car:string){
    clearTimeout(this.grace.get(car));this.grace.delete(car);
  }
  private waitForReconnect(car:string){
    if(this.grace.has(car) || [...this.views.values()].some(v=>v.car===car))return;
    this.grace.set(car,setTimeout(()=>{
      this.grace.delete(car);
      const wasActive=this.order[0]===car;
      if(wasActive && this.order.length===1)return; // Keep the scorecard until another car needs the table.
      this.order=this.order.filter(id=>id!==car);
      this.results.delete(car);
      if(wasActive)this.freshGame();
      this.changed();
    },reconnectMs));
  }
  private freshGame(){
    const revision=this.game.revision+1;
    this.parent=undefined;this.round=undefined;this.game=newGame();this.game.revision=revision;
  }
  private advanceFinished(){
    if(this.game.phase!=='finished' || this.order.length<2)return;
    const finished=this.order.shift()!;
    this.results.set(finished,this.game);this.freshGame();
  }
  reset(){
    if(this.order.length>1)this.order.push(this.order.shift()!);
    this.freshGame();this.changed();
  }
  skipAbsent(id:string){
    if(this.publication)return;
    if([...this.views.values()].some(v=>v.car===this.order[0] && v.player===id))return;
    if(skipSeat(this.game,id)){this.round=undefined;this.advanceFinished();this.changed();}
  }
  event(msg:Record<string,unknown>){
    const peer=String(msg.peer),player=String(msg.player);
    const attached=msg.car as Car ?? {id:player,members:[{player,name:String(msg.name)}]};
    const car={...attached,id:attached.visit || attached.id};
    const view=this.views.get(peer);
    if(msg.event==='leave'){
      if(view){this.views.delete(peer);this.waitForReconnect(view.car);this.updateStatus();}
      return;
    }
    if(this.publication){
      const riders=publishedRiders(this.publication,car);
      if(!riders || !riders.some(m=>m.player===player))return;
      car.members=riders;
    }
    // Adopt scorecards saved by earlier hosts under the original car identifier.
    if(msg.event==='sync' && attached.visit && this.order.includes(attached.id)){
      this.clearGrace(attached.id);
      this.order[this.order.indexOf(attached.id)]=car.id;
    }
    if(msg.event==='sync' && attached.visit && this.results.has(attached.id)){
      this.results.set(car.id,this.results.get(attached.id)!);
      this.results.delete(attached.id);
      this.clearGrace(attached.id);
    }
    if(msg.event==='sync'){
      this.clearGrace(car.id);
      this.views.set(peer,{player,car:car.id,previous:[],revision:-1});
      if(!this.order.includes(car.id) && !this.results.has(car.id))this.order.push(car.id);
      const active=this.order[0];
      if(this.order.length>1 && !this.grace.has(active) && ![...this.views.values()].some(v=>v.car===active)){
        this.order.shift();this.freshGame();
      }
      this.advanceFinished();
      const seat=this.game.seats.find(s=>s.id===player);
      if(this.order[0]===car.id && seat?.skipped && this.game.phase==='playing'){
        seat.skipped=false;this.game.revision++;
      }
      this.changed();return;
    }
    if(!view || view.player!==player || view.car!==car.id || msg.event!=='action')return;
    if(this.results.has(car.id) && msg.action==='again'){
      this.results.delete(car.id);this.order.push(car.id);this.advanceFinished();this.changed();return;
    }
    if(car.id!==this.order[0])return;
    if(msg.revision!==this.game.revision){this.push(peer,view,true);return;}
    if(msg.action==='again' && this.game.phase==='finished'){this.reset();return;}
    const action=String(msg.action);
    if(this.parent?.status==='cancelled')return;
    if(this.publication && this.game.phase==='playing' && this.game.seats.length!==2)return;
    let parent=this.parent;
    let round=this.round;
    let session:string|undefined;
    if(this.game.phase==='playing' && this.game.seats.length===2){
      const current=this.game.turn;
      if(this.game.seats[current].id!==player)return;
      const sessions=this.game.seats.map(s=>car.members.find(m=>m.player===s.id)?.session);
      session=sessions[current];
      if(action==='cancel-round' && parent?.status==='waiting' && round && session===expectedSession(round,this.publication)){
        this.parent={...parent,status:'cancelled'};
        this.round=undefined;
        this.game.revision++;
        this.changed();
        return;
      }
      const bindingsChanged=this.publication
        ? round?.env.red.id!==car.members[0].session || round?.env.blue.id!==car.members[1].session
        : round && (!sessions.includes(round.env.red.id) || !sessions.includes(round.env.blue.id));
      if(round && !round.result && bindingsChanged){
        // A replacement may take over the seat but cannot supply evidence for its predecessor.
        if(this.publication && parent?.status==='waiting'){
          this.parent={...parent,status:'cancelled'};
          this.round=undefined;this.game.revision++;this.changed();return;
        }
        if(!sessions.every(Boolean))return;
        round=undefined;
      }
      const bothPlaying=this.game.seats.every(s=>!s.skipped && Object.keys(s.scores).length<categories.length);
      const other=sessions[1-current];
      if((!round || round.result) && bothPlaying && session && other){
        if(this.publication){
          if(session!==car.members[0].session || other!==car.members[1].session)return;
          const invoked=invokeRound(this.publication,car.id,session,other,this.game.revision);
          round=invoked.round;parent=invoked.run;
        }else round=beginRound(car.id,session,other);
      }
      if(this.publication && round && !round.result && !parent && session && other){
        // Adopt the live child of a pre-publication scorecard at its saved step.
        parent=invokeRound(this.publication,car.id,round.env.red.id,round.env.blue.id,this.game.revision).run;
      }
      if(this.publication && (!round || round.result || parent?.status!=='waiting'))return;
      if(round && !round.result && expectedSession(round,this.publication)!==session)return;
    }
    // The published input order determines the first turn, even when the second rider seats the car.
    const firstRider=this.publication && action==='sit' && !this.game.seats.length ? car.members[0] : undefined;
    if(!act(this.game,firstRider?.player ?? player,firstRider?.name ?? String(msg.name),action,undefined,!!this.publication))return;
    if(round && !round.result && session && action.startsWith('score-')){
      round=recordMove(round,session,car.id+'/'+this.game.revision,this.publication);
      if(parent && this.publication && round.result)parent=finishParent(this.publication,parent,round);
    }
    this.parent=parent;this.round=round;
    if(msg.action==='sit'){
      for(const rider of car.members)act(this.game,rider.player,rider.name,'sit');
    }
    this.advanceFinished();this.changed();
  }
  private changed(){
    const state:Saved={version:2,parent:this.parent,round:this.round,game:this.game,order:this.order,results:Object.fromEntries(this.results)};
    localStorage.setItem(this.storageKey,JSON.stringify(state));
    for(const [peer,view] of this.views)this.push(peer,view,view.revision===-1);
    this.updateStatus();
  }
  private updateStatus(){
    const current=this.game.seats[this.game.turn];
    const absent=this.game.phase==='playing' && current && ![...this.views.values()].some(v=>v.car===this.order[0] && v.player===current.id)
      && this.game.seats.some(s=>s!==current && !s.skipped) ? current : undefined;
    const waiting=Math.max(0,this.order.length-1);
    this.status('Yahtzee · '+this.game.seats.length+' seated'+(waiting?' · '+waiting+' car'+(waiting===1?'':'s')+' waiting':''),render(this.game,''),absent);
  }
  private push(peer:string,view:View,snapshot:boolean){
    const result=this.results.get(view.car);
    let next:Tile[];
    if(result || view.car===this.order[0]){
      const game=result ?? this.game;
      next=render(game,view.player,!!this.publication);
      if(!result && this.parent?.status==='cancelled'){
        next=next.filter(tile=>tile.kind!=='button');
        next.find(tile=>tile.id==='status')!.text='Round stopped. Waiting for a new game.';
      }else if(!result && this.parent?.status==='waiting' && game.seats[game.turn]?.id===view.player){
        next.push({id:'cancel-round',kind:'button',group:'actions',text:'Stop round'});
      }
      if(game.phase==='finished')next.push({id:'again',kind:'button',group:'actions',text:'Play again'});
    }else{
      next=[{id:'title',kind:'heading',group:'header',text:'Waiting for Yahtzee'},
        {id:'position',kind:'text',group:'header',text:'Your car is '+this.order.indexOf(view.car)+' in line.'}];
    }
    const old=new Map(view.previous.map(tile=>[tile.id,JSON.stringify(tile)]));
    const order=next.map(tile=>tile.id);
    const revision=result?.revision ?? this.game.revision;
    this.send({type:'table_update',peer,frame:{type:snapshot?'snapshot':'patch',revision,
      base:view.revision,nodes:snapshot?next:next.filter(tile=>old.get(tile.id)!==JSON.stringify(tile)),
      remove:snapshot?[]:view.previous.filter(tile=>!order.includes(tile.id)).map(tile=>tile.id),
      ...(snapshot || order.join('|')!==view.previous.map(tile=>tile.id).join('|')?{order}:{})}});
    view.previous=next;view.revision=revision;
  }
}
