(() => {
  "use strict";
  const canvas = document.getElementById("globe-canvas");
  if (!canvas) return;
  const ctx = canvas.getContext("2d", { alpha: true });
  if (!ctx) {
    canvas.hidden = true;
    const fallback = document.getElementById("globe-fallback");
    if (fallback) fallback.hidden = false;
    return;
  }
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const points = [
    [37.6,127,1], [59.9,10.8,1], [14.6,121,0], [-1.3,36.8,2], [23.8,90.4,1], [5.6,-.2,2], [38.7,-9.1,0], [49.3,-123.1,0],
    [35.7,139.7,2], [19.4,-99.1,0], [51.5,-.1,1], [-33.9,151.2,2], [40.7,-74,1], [25.2,55.3,0], [-23.5,-46.6,2]
  ];
  const links = [[0,1],[0,2],[1,6],[6,7],[2,4],[3,5],[4,5],[8,0],[7,12],[5,9],[10,6],[11,8],[13,1],[14,9]];
  let width = 0, height = 0, dpr = 1, rotation = -.35, targetRotation = -.35, lastTime = 0, frame = 0, dragging = false, lastX = 0;
  const colors = ["#1b76d6", "#1c5fb3", "#38a0d9"];
  const land = [
    [[-168,72],[-140,70],[-125,54],[-130,43],[-117,32],[-105,24],[-97,18],[-82,24],[-80,8],[-60,12],[-52,28],[-66,48],[-82,59],[-103,69],[-130,73]],
    [[-82,12],[-68,8],[-50,-4],[-45,-20],[-54,-35],[-70,-55],[-77,-38],[-80,-15]],
    [[-11,72],[29,71],[58,58],[90,72],[125,60],[150,48],[143,35],[120,22],[108,8],[92,8],[78,22],[62,25],[49,39],[34,31],[23,38],[13,34],[4,44],[-5,50]],
    [[-17,35],[10,37],[33,30],[43,11],[50,-12],[37,-34],[18,-35],[4,-25],[-7,-5],[-17,14]],
    [[112,-11],[132,-11],[153,-25],[145,-39],[117,-35]],
    [[-52,82],[-24,78],[-38,60],[-56,62]]
  ];
  const rad = (n) => n * Math.PI / 180;
  function size() {
    const rect = canvas.getBoundingClientRect();
    width = rect.width; height = rect.height; dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(width * dpr); canvas.height = Math.round(height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  function project(lat, lon, cx, cy, r, angle) {
    const phi = rad(lat), lambda = rad(lon) + angle;
    const x = Math.cos(phi) * Math.sin(lambda);
    const y = Math.sin(phi);
    const z = Math.cos(phi) * Math.cos(lambda);
    return { x: cx + x * r, y: cy - y * r, z };
  }
  function pathPolygon(poly, cx, cy, r, angle) {
    ctx.beginPath();
    let started = false;
    for (let i = 0; i < poly.length; i++) {
      const p = project(poly[i][1], poly[i][0], cx, cy, r, angle);
      if (p.z < -.1) { started = false; continue; }
      if (!started) { ctx.moveTo(p.x,p.y); started = true; } else ctx.lineTo(p.x,p.y);
    }
    ctx.closePath();
    ctx.fill();
  }
  function draw(time) {
    if (!width || !height) return;
    const dt = Math.min((time - lastTime) / 1000 || .016, .05); lastTime = time;
    if (!dragging && !reducedMotion.matches) targetRotation += dt * .075;
    rotation += (targetRotation - rotation) * .035;
    ctx.clearRect(0,0,width,height);
    const cx = width * .51, cy = height * .5, r = Math.min(width * .39, height * .43);
    const glow = ctx.createRadialGradient(cx-r*.15,cy-r*.3,r*.12,cx,cy,r*1.25);
    glow.addColorStop(0,"rgba(255,255,255,.98)"); glow.addColorStop(.66,"rgba(226,241,255,.96)"); glow.addColorStop(1,"rgba(179,211,242,.32)");
    ctx.beginPath(); ctx.arc(cx,cy,r,0,Math.PI*2); ctx.fillStyle = glow; ctx.fill();
    ctx.save(); ctx.beginPath(); ctx.arc(cx,cy,r,0,Math.PI*2); ctx.clip();
    ctx.strokeStyle="rgba(83,145,204,.16)"; ctx.lineWidth=1;
    for(let lat=-60;lat<=60;lat+=30){
      const yy=cy-Math.sin(rad(lat))*r, rx=Math.cos(rad(lat))*r;
      ctx.beginPath();ctx.ellipse(cx,yy,rx,Math.max(1,rx*.11),0,0,Math.PI*2);ctx.stroke();
    }
    for(let i=0;i<6;i++){const a=(i*Math.PI/6)+rotation;ctx.beginPath();ctx.ellipse(cx,cy,Math.abs(Math.sin(a))*r,r,0,0,Math.PI*2);ctx.stroke();}
    ctx.fillStyle="rgba(103,162,216,.22)";
    land.forEach((poly)=>pathPolygon(poly,cx,cy,r,rotation));
    links.forEach(([a,b],index)=>{
      const p1=project(points[a][0],points[a][1],cx,cy,r,rotation),p2=project(points[b][0],points[b][1],cx,cy,r,rotation);
      if(p1.z<0||p2.z<0)return;
      const lift=Math.max(12,Math.hypot(p2.x-p1.x,p2.y-p1.y)*.24);
      ctx.beginPath();ctx.moveTo(p1.x,p1.y);ctx.quadraticCurveTo((p1.x+p2.x)/2,(p1.y+p2.y)/2-lift,p2.x,p2.y);
      ctx.strokeStyle=`rgba(34,117,201,${.17+Math.sin(time/700+index)*.08})`;ctx.lineWidth=1.15;ctx.setLineDash([3,5]);ctx.stroke();ctx.setLineDash([]);
    });
    points.forEach((point,index)=>{
      const p=project(point[0],point[1],cx,cy,r,rotation);if(p.z<0)return;
      const pulse=reducedMotion.matches?0:Math.sin(time/500+index*1.7)*1.5;
      ctx.beginPath();ctx.arc(p.x,p.y,2.4+pulse*.25,0,Math.PI*2);ctx.fillStyle=colors[point[2]];ctx.fill();
      ctx.beginPath();ctx.arc(p.x,p.y,5.5+pulse,0,Math.PI*2);ctx.strokeStyle=`rgba(37,120,203,${.16+Math.max(0,pulse)*.06})`;ctx.lineWidth=.8;ctx.stroke();
    });
    ctx.restore();
    ctx.beginPath();ctx.arc(cx,cy,r,0,Math.PI*2);ctx.strokeStyle="rgba(105,159,207,.45)";ctx.lineWidth=1;ctx.stroke();
    const edge=ctx.createRadialGradient(cx,cy,r*.82,cx,cy,r*1.05);edge.addColorStop(0,"rgba(57,128,194,0)");edge.addColorStop(1,"rgba(61,136,203,.14)");
    ctx.beginPath();ctx.arc(cx,cy,r,0,Math.PI*2);ctx.fillStyle=edge;ctx.fill();
    if(!reducedMotion.matches) frame=requestAnimationFrame(draw);
  }
  function restart(){cancelAnimationFrame(frame);lastTime=0;draw(performance.now());}
  canvas.addEventListener("pointerdown",(event)=>{dragging=true;lastX=event.clientX;canvas.setPointerCapture(event.pointerId);});
  canvas.addEventListener("pointermove",(event)=>{if(!dragging)return;targetRotation+=(event.clientX-lastX)/Math.max(width,1)*2.5;lastX=event.clientX;});
  canvas.addEventListener("pointerup",()=>{dragging=false;});
  canvas.addEventListener("pointercancel",()=>{dragging=false;});
  canvas.addEventListener("keydown",(event)=>{if(event.key==="ArrowLeft"||event.key==="ArrowRight"){event.preventDefault();targetRotation+=(event.key==="ArrowLeft"?-.15:.15);if(reducedMotion.matches)restart();}});
  const observer = new IntersectionObserver((entries)=>entries.forEach((entry)=>{if(entry.isIntersecting)entry.target.classList.add("is-visible");}),{threshold:.12});
  document.querySelectorAll(".reveal").forEach((item)=>observer.observe(item));
  window.addEventListener("resize",()=>{size();restart();},{passive:true});
  reducedMotion.addEventListener?.("change",restart);
  size();restart();
})();
