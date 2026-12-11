export function floorSample(video){
  if(video.readyState<2 || !video.videoWidth)return null;
  const canvas=document.createElement('canvas');
  canvas.width=192;canvas.height=144;
  const ctx=canvas.getContext('2d');
  ctx.drawImage(video,0,0,canvas.width,canvas.height);
  const rgba=ctx.getImageData(0,0,canvas.width,canvas.height).data;
  let raw='';
  for(let i=0;i<rgba.length;i+=4)raw+=String.fromCharCode((rgba[i]+2*rgba[i+1]+rgba[i+2])>>2);
  return btoa(raw);
}

export function floorPixel(video,event){
  const rect=video.getBoundingClientRect(), fit=getComputedStyle(video).objectFit;
  const ratios=[rect.width/video.videoWidth,rect.height/video.videoHeight];
  const scale=fit==='cover'?Math.max(...ratios):Math.min(...ratios);
  const width=fit==='fill'?rect.width:video.videoWidth*scale;
  const height=fit==='fill'?rect.height:video.videoHeight*scale;
  const u=.5+(event.clientX-rect.left-rect.width/2)/width;
  const v=.5+(event.clientY-rect.top-rect.height/2)/height;
  return u>=0 && u<=1 && v>=0 && v<=1?{u,v}:null;
}

function setMapProjection(canvas,left,right,bottom,top,scale){
  canvas.mapPoint=event=>{
    const box=canvas.getBoundingClientRect();
    const x=(event.clientX-box.left)/box.width*canvas.width;
    const y=(event.clientY-box.top)/box.height*canvas.height;
    const point=[(left+right)/2+(x-canvas.width/2)/scale,(bottom+top)/2-(y-canvas.height/2)/scale];
    return point[0]>=left && point[0]<=right && point[1]>=bottom && point[1]<=top?point:null;
  };
}

export function drawFloorView(canvas,map){
  const ctx=canvas.getContext('2d'),points=map.footprints.flat();
  canvas.hidden=!points.length;
  if(canvas.hidden)return;
  const xs=points.map(p=>p[0]),ys=points.map(p=>p[1]);
  const left=Math.min(...xs),right=Math.max(...xs),bottom=Math.min(...ys),top=Math.max(...ys);
  const scale=Math.min((canvas.width-10)/Math.max(.001,right-left),(canvas.height-10)/Math.max(.001,top-bottom));
  setMapProjection(canvas,left,right,bottom,top,scale);
  const xy=([x,y])=>[canvas.width/2+scale*(x-(right+left)/2),canvas.height/2-scale*(y-(top+bottom)/2)];
  ctx.fillStyle='#404040';ctx.fillRect(0,0,canvas.width,canvas.height);
  ctx.fillStyle='#c8c8c8';
  for(const polygon of map.footprints){
    ctx.beginPath();ctx.moveTo(...xy(polygon[0]));for(const p of polygon.slice(1))ctx.lineTo(...xy(p));ctx.closePath();ctx.fill();
  }
  for(const [p,color] of [[map.goal,'#af3720'],[map.position,'#2461ad']]){
    if(p){ctx.beginPath();ctx.arc(...xy(p),4,0,2*Math.PI);ctx.fillStyle=color;ctx.fill();}
  }
}

// A known game may supply its own rendered RGBA minimap in the same world frame.
export function renderAuthoredMap(canvas,model,mini,pose){
  if(!model || typeof model.map_id!=='string')return false;
  const view=mini?.map_id===model.map_id?mini:model;
  const valid=p=>Array.isArray(p) && p.length===2 && p.every(Number.isFinite);
  const polygons=view.polygons ?? model.polygons;
  const shapes=Array.isArray(polygons)?polygons.filter(p=>Array.isArray(p) && p.length>=3 && p.length<=256 && p.every(valid)):[];
  const ctx=canvas.getContext('2d');
  let image=null,bounds=view.bounds;
  if(view.rgba && Number.isInteger(view.width) && Number.isInteger(view.height) &&
      view.width>0 && view.height>0 && view.width<=96 && view.height<=96 &&
      typeof view.rgba==='string' && view.rgba.length===Math.ceil(view.width*view.height*4/3)*4 &&
      Array.isArray(bounds) && bounds.length===4 && bounds.every(Number.isFinite) && bounds[2]>bounds[0] && bounds[3]>bounds[1]){
    try{
      const raw=atob(view.rgba);
      if(raw.length===4*view.width*view.height){
        image=document.createElement('canvas');image.width=view.width;image.height=view.height;
        const pixels=new ImageData(Uint8ClampedArray.from(raw,c=>c.charCodeAt(0)),view.width,view.height);
        image.getContext('2d').putImageData(pixels,0,0);
      }
    }catch{return false;}
  }
  if(!image && !Array.isArray(polygons))return false;
  const position=valid(view.position)?view.position:pose?[pose.x,pose.y]:null;
  const goal=valid(view.goal)?view.goal:pose?.goal;
  if(!image){
    let left=Infinity,right=-Infinity,bottom=Infinity,top=-Infinity;
    function include([x,y]){left=Math.min(left,x);right=Math.max(right,x);bottom=Math.min(bottom,y);top=Math.max(top,y);}
    for(const shape of shapes)for(const p of shape)include(p);
    if(valid(position))include(position);
    if(valid(goal))include(goal);
    bounds=Number.isFinite(left)?[left-1,bottom-1,right+1,top+1]:[-1,-1,1,1];
  }
  const [left,bottom,right,top]=bounds;
  const scale=Math.min(canvas.width/(right-left),canvas.height/(top-bottom));
  setMapProjection(canvas,left,right,bottom,top,scale);
  const xy=([x,y])=>[canvas.width/2+(x-(left+right)/2)*scale,canvas.height/2-(y-(bottom+top)/2)*scale];
  ctx.fillStyle='#c8c8c8';ctx.fillRect(0,0,canvas.width,canvas.height);
  if(image)ctx.drawImage(image,...xy([left,top]),(right-left)*scale,(top-bottom)*scale);
  else{
    ctx.fillStyle='#222';
    for(const shape of shapes){
      ctx.beginPath();ctx.moveTo(...xy(shape[0]));
      for(const p of shape.slice(1))ctx.lineTo(...xy(p));ctx.closePath();ctx.fill();
    }
  }
  if(valid(goal)){ctx.beginPath();ctx.arc(...xy(goal),5,0,2*Math.PI);ctx.strokeStyle='#b33119';ctx.lineWidth=2;ctx.stroke();}
  if(valid(position)){
    const [x,y]=xy(position);ctx.beginPath();ctx.arc(x,y,4,0,2*Math.PI);ctx.fillStyle='#2461ad';ctx.fill();
    if(Number.isFinite(pose?.yaw)){
      ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(x+10*Math.cos(pose.yaw),y-10*Math.sin(pose.yaw));ctx.strokeStyle='#2461ad';ctx.stroke();
    }
  }
  return true;
}
