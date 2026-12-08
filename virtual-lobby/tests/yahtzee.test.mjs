import test from 'node:test';
import assert from 'node:assert/strict';
import {act, categories, newGame, scoreOptions} from '../src/games/Yahtzee.ts';

test('two players finish thirteen rounds without overwriting scores',()=>{
  const g=newGame();
  for(const id of ['A','B'])assert(act(g,id,id,'sit'));
  assert(!act(g,'B','B','start'));
  assert(act(g,'A','A','start'));
  for(let round=0;round<13;round++)for(const id of ['A','B']){
    assert(!act(g,id==='A'?'B':'A','other','roll'));
    assert(!act(g,id,id,'score-0'));
    assert(act(g,id,id,'roll',()=>3));
    assert(act(g,id,id,'hold-0'));
    assert(act(g,id,id,'roll',()=>4));
    assert.equal(g.dice[0],3);
    assert(act(g,id,id,'roll',()=>5));
    assert(!act(g,id,id,'roll'));
    assert(act(g,id,id,'score-'+round));
  }
  assert.equal(g.phase,'finished');
  assert.equal(Object.keys(g.seats[0].scores).length,13);
});
test('straights, full house, and the forced upper joker rule',()=>{
  const s={id:'a',name:'A',scores:{},bonus:0};
  assert.equal(scoreOptions([2,3,4,5,6],s)[10],40);
  assert.equal(scoreOptions([4,4,4,2,2],s)[8],25);
  assert.equal(scoreOptions([1,1,2,3,4],s)[9],30);
  s.scores.Yahtzee=50;
  const g=newGame();Object.assign(g,{phase:'playing',seats:[s],dice:[6,6,6,6,6],rolls:1});
  assert(!act(g,'a','A','score-8'));assert(act(g,'a','A','score-5'));assert.equal(s.bonus,100);
  assert.equal(scoreOptions(g.dice,s)[categories.indexOf('Full house')],25);
});

test('remaining car can finish when the other seat is skipped mid-turn',async()=>{
  const {skipSeat,render}=await import('../src/games/Yahtzee.ts');
  const g=newGame();
  for(const id of ['A','B'])act(g,id,id,'sit');
  act(g,'A','A','start');
  act(g,'A','A','roll',()=>5);
  assert(skipSeat(g,'A'));
  assert.equal(g.rolls,0);
  assert(!skipSeat(g,'B'));
  for(let i=0;i<13;i++){
    assert(act(g,'B','B','roll',()=>3));
    assert(act(g,'B','B','score-'+i));
  }
  assert.equal(g.phase,'finished');
  assert.match(render(g,'B').find(n=>n.id==='status').text,/^B won/);
});

test('one car plays individual turns while other cars wait in order',async t=>{
  const {TableHost}=await import('../src/games/TableHost.ts');
  const saved=new Map(), frames=new Map();
  const previous=Object.getOwnPropertyDescriptor(globalThis,'localStorage');
  Object.defineProperty(globalThis,'localStorage',{configurable:true,value:{
    getItem:key=>saved.get(key),setItem:(key,value)=>saved.set(key,value)
  }});
  t.after(()=>{if(previous)Object.defineProperty(globalThis,'localStorage',previous);else delete globalThis.localStorage;});
  const host=new TableHost('table',msg=>frames.set(msg.peer,msg.frame),()=>{});
  t.after(()=>host.dispose());
  const group={id:'a',members:[{player:'a',name:'Amy'},{player:'b',name:'Bea'}]};
  function event(player,car,action){
    host.event({peer:player,player,name:car.members.find(m=>m.player===player).name,car,
      event:action?'action':'sync',action,revision:frames.get(player)?.revision});
  }
  const solo=id=>({id,members:[{player:id,name:id}]});
  event('a',group);event('b',group);event('c',solo('c'));event('d',solo('d'));
  event('a',group,'sit');event('a',group,'start');
  event('c',solo('c'),'roll');event('b',group,'roll');
  let state=JSON.parse(saved.get('table'));
  assert.equal(state.game.rolls,0);assert.deepEqual(state.game.seats.map(s=>s.id),['a','b']);
  for(let round=0;round<13;round++)for(const player of ['a','b']){
    event(player,group,'roll');
    const g=JSON.parse(saved.get('table')).game;
    const index=scoreOptions(g.dice,g.seats[g.turn]).findIndex(x=>x!==null);
    event(player,group,'score-'+index);
  }
  state=JSON.parse(saved.get('table'));
  assert.deepEqual(state.order,['c','d']);assert.equal(state.results.a.phase,'finished');
  event('c',solo('c'),'sit');event('c',solo('c'),'start');event('c',solo('c'),'roll');
  assert.equal(JSON.parse(saved.get('table')).game.rolls,1);
});
