export type Tile = { id: string; text: string; kind: 'heading'|'text'|'button'; group: string; disabled?: boolean; pressed?: boolean };
type Seat = {id: string; name: string; scores: Record<string, number>; bonus: number; skipped?: boolean};
export const categories = ['Aces','Twos','Threes','Fours','Fives','Sixes','Three of a kind','Four of a kind','Full house','Small straight','Large straight','Yahtzee','Chance'];
export type Game = {seats: Seat[]; phase: 'seating'|'playing'|'finished'; turn: number; rolls: number; dice: number[]; held: boolean[]; revision: number};
export const newGame = (): Game => ({seats:[], phase:'seating', turn:0, rolls:0, dice:[1,1,1,1,1], held:Array(5).fill(false), revision:0});

function upper(seat: Seat) { return categories.slice(0,6).reduce((n,key)=>n+(seat.scores[key] || 0),0); }
function total(seat: Seat) { return Object.values(seat.scores).reduce((a,b)=>a+b,0) + seat.bonus + (upper(seat)>=63?35:0); }

export function scoreOptions(dice: number[], seat: Seat): (number|null)[] {
  const counts = Array.from({length:6},(_,i)=>dice.filter(n=>n===i+1).length);
  const sum = dice.reduce((a,b)=>a+b,0), most=Math.max(...counts);
  const run = counts.map(n=>n?'1':'0').join('');
  const joker = most===5 && 'Yahtzee' in seat.scores;
  const forcedUpper = joker && !(categories[dice[0]-1] in seat.scores);
  const lowerOpen = categories.slice(6).some(c=>!(c in seat.scores));
  const values = [...counts.map((n,i)=>n*(i+1)), most>=3?sum:0, most>=4?sum:0,
    joker || (counts.includes(3)&&counts.includes(2)) ?25:0,
    joker || run.includes('1111') ?30:0, joker || run.includes('11111') ?40:0, most===5?50:0, sum];
  return values.map((value,i) => categories[i] in seat.scores ||
    (forcedUpper && i!==dice[0]-1) || (joker && !forcedUpper && lowerOpen && i<6) ? null : value);
}

function advanceTurn(g:Game) {
  g.rolls=0;g.held.fill(false);
  for(let offset=1;offset<=g.seats.length;offset++){
    const i=(g.turn+offset)%g.seats.length, candidate=g.seats[i];
    if(!candidate.skipped && Object.keys(candidate.scores).length<categories.length){g.turn=i;return;}
  }
  g.phase='finished';
}

// Presence is checked by the desktop host immediately before this operation.
export function skipSeat(g:Game, id:string) {
  const current=g.seats[g.turn];
  if(g.phase!=='playing' || current?.id!==id || !g.seats.some(s=>s!==current && !s.skipped))return false;
  current.skipped=true;
  advanceTurn(g);g.revision++;
  return true;
}

// Only this desktop reducer rolls dice, accepts turns, and changes scores.
export function act(g: Game, id: string, name: string, action: string, roll=()=>1+Math.floor(Math.random()*6), sharedStart=false): boolean {
  const seat = g.seats.find(s=>s.id===id);
  if (action==='sit' && g.phase==='seating' && !seat) {
    g.seats.push({id,name,scores:{},bonus:0});
  } else if (action==='start' && g.phase==='seating' && seat && (sharedStart || g.seats[0]===seat)) {
    g.phase='playing';
  } else if (g.phase==='playing' && seat && seat===g.seats[g.turn]) {
    if (action==='roll' && g.rolls<3) {
      g.dice=g.dice.map((n,i)=>g.held[i]?n:roll()); g.rolls++;
    } else if (/^hold-[0-4]$/.test(action) && g.rolls>0 && g.rolls<3) {
      const i=Number(action.slice(5)); g.held[i]=!g.held[i];
    } else if (/^score-(?:[0-9]|1[0-2])$/.test(action) && g.rolls>0) {
      const i=Number(action.slice(6)), points=scoreOptions(g.dice,seat)[i];
      if (points===null) return false;
      if (seat.scores.Yahtzee===50 && g.dice.every(n=>n===g.dice[0])) seat.bonus+=100;
      seat.scores[categories[i]]=points;
      advanceTurn(g);
    } else return false;
  } else return false;
  g.revision++;
  return true;
}

export function render(g: Game, id: string, sharedStart=false): Tile[] {
  const tiles: Tile[] = [{id:'title',text:'Yahtzee',kind:'heading',group:'header'}];
  const seat=g.seats.find(s=>s.id===id), turn=g.seats[g.turn];
  const myTurn=g.phase==='playing' && seat===turn;
  const button=(id:string,text:string,group:string,disabled=false,pressed?:boolean)=>tiles.push({id,text,group,kind:'button',disabled,pressed});
  let status='Ready to play.';
  if (g.phase==='seating' && seat && !sharedStart) status='Waiting for the first player to start.';
  if (g.phase==='playing') status=(myTurn?'Your turn':turn.name+'’s turn')+' · '+(3-g.rolls)+' rolls left';
  if (g.phase==='finished') {
    const finishers=g.seats.filter(s=>!s.skipped);
    const high=Math.max(...finishers.map(total));
    status=finishers.filter(s=>total(s)===high).map(s=>s.name).join(' & ')+' won with '+high+' points';
  }
  tiles.push({id:'status',text:status,kind:'text',group:'header'});
  if (g.phase==='seating') {
    if (!seat) button('sit','Join game','actions',false);
    if (seat && (sharedStart || seat===turn)) button('start','Start game','actions');
  } else if (g.phase==='playing') {
    g.dice.forEach((n,i)=>button('hold-'+i,g.rolls?String(n):'–','dice',!myTurn || !g.rolls || g.rolls===3,g.held[i]));
    button('roll',g.rolls?'Roll again':'Roll dice','actions',!myTurn || g.rolls===3);
  }
  for (const s of g.seats) tiles.push({id:'seat-'+s.id,text:s.name+' · '+total(s)+' pts'+(s.skipped?' · skipped':''),kind:'text',group:'players'});
  if (turn && g.phase!=='seating') {
    const sheet=g.phase==='finished' && seat?seat:turn, choices=scoreOptions(g.dice,sheet);
    categories.forEach((key,i)=>button('score-'+i,key+' · '+(sheet.scores[key] ?? (g.rolls && choices[i]!==null?choices[i]:'—')),
      'scores',!myTurn || !g.rolls || choices[i]===null));
    tiles.push({id:'bonus',text:'Upper bonus '+(upper(sheet)>=63?35:0)+' · Yahtzee bonus '+sheet.bonus,kind:'text',group:'scores'});
  }
  return tiles;
}
