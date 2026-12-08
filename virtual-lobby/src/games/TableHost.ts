import {act, newGame, render, skipSeat, type Tile, type Game} from './Yahtzee';

type GuestView = {player:string; previous:Tile[]; revision:number};
export class TableHost {
  private game:Game;
  private views=new Map<string,GuestView>();
  constructor(private storageKey:string, private send:(msg:Record<string,unknown>)=>void, private status:(text:string, tiles:Tile[], absent?:{id:string; name:string})=>void) {
    this.game=newGame();
    try { const saved=JSON.parse(localStorage.getItem(storageKey)||'null'); if(saved?.version===1) this.game=saved.game; } catch {}
    this.updateStatus();
  }
  reset() {
    const revision=this.game.revision+1;
    this.game=newGame();this.game.revision=revision;
    this.changed();
  }
  skipAbsent(id:string) {
    if([...this.views.values()].some(view=>view.player===id))return;
    if(skipSeat(this.game,id))this.changed();
  }
  event(msg:Record<string,unknown>) {
    const car=msg.car as {id:string;members:{player:string;name:string}[]}|undefined;
    const peer=String(msg.peer), player=car?.id ?? String(msg.player);
    const name=car && car.members.length>1 ? car.members.map(rider=>rider.name).join(' + ') : String(msg.name);
    if (msg.event==='leave') {this.views.delete(peer);this.updateStatus();return;}
    const seat=this.game.seats.find(s=>s.id===player);
    if (msg.event==='roster'){
      if(seat && seat.name!==name){seat.name=name;this.changed();}
      return;
    }
    if (msg.event==='sync') {
      this.views.set(peer,{player,previous:[],revision:-1});
      this.push(peer,true);
      if(seat && this.game.phase!=='finished' && (seat.skipped || seat.name!==name)){
        seat.skipped=false;seat.name=name;this.game.revision++;this.changed();
      }else this.updateStatus();
      return;
    }
    const view=this.views.get(peer);
    if (!view || view.player!==player) return;
    if (msg.revision!==this.game.revision) {this.push(peer,true);return;}
    if (msg.event==='action' && act(this.game,player,name,String(msg.action))) this.changed();
  }
  private changed() {
    localStorage.setItem(this.storageKey,JSON.stringify({version:1,game:this.game}));
    for (const peer of this.views.keys()) this.push(peer,false);
    this.updateStatus();
  }
  private updateStatus() {
    const current=this.game.seats[this.game.turn];
    const absent=this.game.phase==='playing' && current && ![...this.views.values()].some(v=>v.player===current.id)
      && this.game.seats.some(s=>s!==current && !s.skipped) ? current : undefined;
    this.status('Yahtzee · '+this.game.seats.length+' seated · '+this.views.size+' connected',render(this.game,''),absent);
  }
  private push(peer:string,snapshot:boolean) {
    const view=this.views.get(peer)!;
    const next=render(this.game,view.player);
    const old=new Map(view.previous.map(tile=>[tile.id,JSON.stringify(tile)]));
    const order=next.map(tile=>tile.id);
    this.send({type:'table_update',peer,frame:{type:snapshot?'snapshot':'patch',revision:this.game.revision,
      base:view.revision, nodes:snapshot?next:next.filter(tile=>old.get(tile.id)!==JSON.stringify(tile)),
      remove:snapshot?[]:view.previous.filter(tile=>!order.includes(tile.id)).map(tile=>tile.id),
      ...(snapshot || order.join('|')!==view.previous.map(tile=>tile.id).join('|')?{order}:{})}});
    view.previous=next;view.revision=this.game.revision;
  }
}
