'use strict';
const $=id=>document.getElementById(id), form=$('media-form');
let type='video', tools=null, metadata=null, pending=null, timer=null;
function show(text='',ok=false){$('message').textContent=text;$('message').hidden=!text;$('message').classList.toggle('ok',ok);}
function choices(e,items,selected){e.replaceChildren(...items.map(([v,t])=>new Option(t,v)));if(selected&&items.some(i=>i[0]===selected))e.value=selected;}
function syncButtons(){
    const q=$('quality'), mayDownload=tools?.yt_dlp&&tools?.ffmpeg&&metadata&&$('authorized').checked&&!!q.value&&!q.disabled;
    $('download').disabled=!mayDownload;
    $('preview').disabled=!tools?.yt_dlp||!!pending;
    $('video').disabled=!!metadata&&!metadata.qualities.video.length;
    $('audio').disabled=!!metadata&&!metadata.qualities.has_audio;
}
function quality(){
    const q=$('quality'), previous=q.value; let items=[];
    if(metadata){
        if(type==='video')items=metadata.qualities.video.map(x=>[x.value,x.label]);
        else if(metadata.qualities.has_audio){
            if(['wav','flac'].includes($('format').value))items=[['source','Source quality (lossless output)']];
            else items=metadata.qualities.audio.map(x=>[x.value,x.label]);
        }
    }
    choices(q,items.length?items:[['',pending?'Detecting available quality…':metadata?'No matching source quality':'Paste link to detect quality']],previous);
    q.disabled=!items.length;syncButtons();
}
function setType(t){
    type=t;$('video').setAttribute('aria-pressed',String(t==='video'));$('audio').setAttribute('aria-pressed',String(t==='audio'));
    const formats=t==='video'?tools?.video_formats:tools?.audio_formats;
    choices($('format'),formats?Object.entries(formats):[], $('format').value);
    $('format').disabled=!formats;
    quality();
}
$('video').onclick=()=>setType('video');$('audio').onclick=()=>setType('audio');$('format').onchange=quality;setType('video');
function clearPreview(){$('preview-box').replaceChildren();$('preview-box').hidden=true;}
function canDetect(){return tools?.yt_dlp&&$('authorized').checked&&$('url').value.trim()&&$('url').checkValidity();}
function invalidate(){
    clearTimeout(timer);
    if(pending){pending.abort();pending=null;}
    metadata=null;
    clearPreview();
    $('preview').textContent='Preview';
    quality();
    show();
    if(canDetect())timer=setTimeout(detect,650);
}
$('url').addEventListener('input',invalidate);$('playlist').onchange=invalidate;$('authorized').onchange=invalidate;
async function setup(){
    try{
        const r=await fetch('/api/health');if(!r.ok)throw Error();tools=await r.json();$('playlist-limit').textContent=tools.playlist_limit||25;if(tools.render_mode){$('render-note').textContent='Render: 128 MB per download. High-resolution video requires a compatible format (try MKV).';$('render-note').hidden=false;}setType(type);
        if(!tools.yt_dlp||!tools.ffmpeg)show('Install '+[!tools.yt_dlp?'yt-dlp':'',!tools.ffmpeg?'FFmpeg':''].filter(Boolean).join(' and ')+', then refresh.');
        if(canDetect())timer=setTimeout(detect,100);
    }catch{show('Server unavailable. Start the application and refresh.');syncButtons();}
}
setup();
function valid(){return $('url').reportValidity()&&$('authorized').reportValidity();}
function errorText(data){return typeof data?.detail==='string'?data.detail:'Unable to complete the request. Check the supplied details.';}
function renderPreview(data){
    clearPreview();const box=$('preview-box');
    if(data.thumbnail){const img=document.createElement('img');img.src=data.thumbnail;img.alt='Media thumbnail';img.referrerPolicy='no-referrer';img.onerror=()=>img.remove();box.append(img);}
    const info=document.createElement('div'),h=document.createElement('h2'),p=document.createElement('p');h.textContent=data.title;
    const s=data.duration,d=Number.isFinite(s)?Math.floor(s/60)+':'+String(Math.floor(s%60)).padStart(2,'0'):'';
    p.textContent=[data.platform,d,Number.isInteger(data.entries)?data.entries+' playlist items':''].filter(Boolean).join(' · ');
    info.append(h,p);box.append(info);box.hidden=false;
}
async function detect(){
    if(!canDetect())return;
    clearTimeout(timer);if(pending)pending.abort();
    const controller=new AbortController();pending=controller;metadata=null;
    show('');$('preview').textContent='Detecting…';quality();
    const req=new URLSearchParams(new FormData(form));
    try{
        const res=await fetch('/api/preview',{method:'POST',body:req,signal:controller.signal});
        const data=await res.json();if(!res.ok)throw Error(errorText(data));
        if(pending!==controller)return;
        metadata=data;renderPreview(data);
        if(!data.qualities.video.length&&data.qualities.has_audio)setType('audio');
        else if(!data.qualities.has_audio&&data.qualities.video.length)setType('video');
        else quality();
        if(!data.qualities.video.length&&!data.qualities.has_audio)show('No directly streamable formats were found.');
    }catch(e){if(e.name!=='AbortError'&&pending===controller){show(e.message);}}
    finally{if(pending===controller){pending=null;$('preview').textContent='Preview';quality();}}
}
$('preview').onclick=()=>{if(valid())detect();};
form.addEventListener('submit',e=>{
    if(!valid()||$('download').disabled){e.preventDefault();return;}
    show('Download requested. Check your browser downloads. You can cancel there.',true);
});
$('download-frame').addEventListener('load',()=>{try{const text=$('download-frame').contentDocument?.body?.textContent.trim();if(text?.startsWith('{'))show(errorText(JSON.parse(text)));}catch{}});
