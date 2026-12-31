import type {SessionDescriptor} from './index.js';
import {PlaybackError, responseError} from './playback-error.js';
import {nextPlayoutTime} from './playout.js';

/** PCM and JPEG share the Web Audio clock; feedback bounds the server's queue. */
export class SocketPlayback extends EventTarget {
  private socket?: WebSocket;
  private context?: AudioContext;
  private canvas = document.createElement('canvas');
  private stream?: MediaStream;
  private recordingDestination?: MediaStreamAudioDestinationNode;
  private sources = new Set<AudioBufferSourceNode>();
  private frames: {at:number;image:ImageBitmap}[] = [];
  private acknowledgments: {at:number;samples:number;epoch:number}[] = [];
  private heartbeat?: ReturnType<typeof setInterval>;
  private timer?: ReturnType<typeof setInterval>;
  private timeout?: ReturnType<typeof setTimeout>;
  private requests = new AbortController();
  private awaitingPong = false;
  private epoch = 0;
  private end = 0;
  private closed = false;
  private initialized = false;
  private playbackReady = false;
  private originalMuted: boolean;
  private portrait?:ImageBitmap;
  private idle=true;
  private underruns=0;
  private lastSamples=0;
  private turnEnds=new Set<number>();
  private lastStats=0;
  constructor(private session:SessionDescriptor, private video:HTMLVideoElement) {
    super();this.originalMuted=video.muted;
  }
  private event(type:string, detail?:unknown) {this.dispatchEvent(new CustomEvent(type,{detail}));}
  private send(event:object) {if(this.socket?.readyState===WebSocket.OPEN)this.socket.send(JSON.stringify(event));}
  private fail(error:PlaybackError) {
    if(this.closed)return;
    this.close();
    this.event('error',error);
  }
  async connect() {
    const url=new URL(`/v1/sessions/${this.session.id}/playback`,this.session.url);
    url.protocol=url.protocol==='https:'?'wss:':'ws:';
    const socket=this.socket=new WebSocket(url);
    this.timeout=setTimeout(()=>this.fail(new PlaybackError('Playback WebSocket timed out.','transient')),15000);
    socket.onopen=()=>this.send({token:this.session.token});
    // The close event follows a WebSocket error and carries the server's status code.
    socket.onclose=({code})=>{
      if(code===4401||code===4403)this.fail(responseError(401));
      else if(code===4404)this.fail(responseError(404));
      else if(code===4400)this.fail(new PlaybackError('Playback is unavailable. Reopen the viewer or start a new session.','terminal'));
      else this.fail(new PlaybackError('Playback WebSocket disconnected.','transient'));
    };
    let messages=Promise.resolve();
    socket.onmessage=({data})=>{
      // Preserve decode order. The server bounds outstanding audio to one second.
      messages=messages.then(()=>this.receive(JSON.parse(data))).catch(error=>this.fail(
        error instanceof PlaybackError ? error : new PlaybackError('Unable to load avatar playback.','transient')
      ));
    };
  }
  private async receive(event:any) {
    if(this.closed)return;
    if(event.type==='pong') {
      this.awaitingPong=false;
    } else if(event.type==='connected'&&!this.context) {
      this.epoch=event.epoch;
      this.context=new AudioContext({sampleRate:48000});
      this.canvas.width=this.canvas.height=512;
      const response=await fetch(`${this.session.url}/v1/sessions/${this.session.id}/portrait`,{
        headers:{Authorization:`Bearer ${this.session.token}`},signal:this.requests.signal
      });
      if(!response.ok)throw responseError(response.status);
      const image=await createImageBitmap(await response.blob());
      if(this.closed){image.close();return;}
      this.portrait=image;this.canvas.getContext('2d')!.drawImage(image,0,0,512,512);
      this.stream=this.canvas.captureStream(25);this.video.srcObject=this.stream;
      // Only the Web Audio output plays sound; the video stream contains pictures.
      this.video.muted=true;this.video.playsInline=true;this.initialized=true;
      clearTimeout(this.timeout);
      this.heartbeat=setInterval(()=>{
        if(this.awaitingPong){
          this.fail(new PlaybackError('Playback WebSocket stopped responding.','transient'));
          return;
        }
        this.awaitingPong=event.heartbeat===true;
        this.send({type:'ping'});
      },10000);
      this.timer=setInterval(()=>this.tick(),10);
      this.event('connected');
      if(this.closed)return;
      // Autoplay may require a click. Never mark playback ready before permission.
      if(this.context.state==='suspended')this.event('autoplayblocked');
      else await this.play().catch(()=>this.event('autoplayblocked'));
    } else if(event.type==='idle') {
      if(event.epoch!==this.epoch||this.context?.state!=='running')return;
      const bytes=Uint8Array.from(atob(event.image),(c)=>c.charCodeAt(0));
      const image=await createImageBitmap(new Blob([bytes],{type:'image/jpeg'}));
      if(!this.closed&&event.epoch===this.epoch){
        if(!this.frames.length&&!this.acknowledgments.length){
          this.canvas.getContext('2d')!.drawImage(image,0,0,512,512);
          if(!this.idle){this.idle=true;this.event('statechange','ready');}
        }
        this.send({type:'idle_played',sequence:event.sequence,epoch:event.epoch});
      }
      image.close();
    } else if(event.type==='media') {
      if(event.epoch!==this.epoch)return;
      const bytes=Uint8Array.from(atob(event.audio),(c)=>c.charCodeAt(0));
      const imageBytes=Uint8Array.from(atob(event.image),(c)=>c.charCodeAt(0));
      const image=await createImageBitmap(new Blob([imageBytes],{type:'image/jpeg'}));
      if(this.closed||event.epoch!==this.epoch){image.close();return;}
      const context=this.context!,buffer=context.createBuffer(1,bytes.length/2,48000),samples=buffer.getChannelData(0),view=new DataView(bytes.buffer);
      for(let i=0;i<samples.length;i++)samples[i]=view.getInt16(i*2,true)/32768;
      const now=context.currentTime;
      const at=nextPlayoutTime(now,this.end);
      if(this.end>0&&at>this.end&&!this.turnEnds.has(this.lastSamples))this.underruns++;
      this.lastSamples=event.samples;
      for(const end of this.turnEnds)if(end<event.samples)this.turnEnds.delete(end);
      const source=context.createBufferSource();source.buffer=buffer;source.connect(context.destination);
      if(this.recordingDestination)source.connect(this.recordingDestination);
      this.sources.add(source);source.onended=()=>{this.sources.delete(source);source.disconnect();};source.start(at);
      this.end=at+buffer.duration;
      this.idle=false;
      const latency=context.outputLatency||context.baseLatency||0;
      this.frames.push({at:at+latency,image});
      this.acknowledgments.push({at:this.end+latency,samples:event.samples,epoch:event.epoch});
      this.event('media');
    } else {
      if(event.type==='interrupted'){
        this.epoch=event.epoch;this.clear();
        if(this.playbackReady)this.event('statechange','ready');
      }
      if(event.type==='playback_ready'){this.playbackReady=true;this.event('statechange','ready');}
      if(event.type==='speaking'&&this.playbackReady)this.event('statechange','speaking');
      if(event.type==='turn_end'){this.turnEnds.add(event.target_samples);this.event('turnend',event);}
      if(event.type==='error')this.fail(new PlaybackError(event.message,'terminal'));
      this.event('event',event);
    }
  }
  private tick() {
    const context=this.context;if(!context||context.state!=='running')return;
    if(context.currentTime-this.lastStats>=1){
      this.lastStats=context.currentTime;
      this.send({type:'playback_stats',epoch:this.epoch,buffer_ms:Math.round(Math.max(0,this.end-context.currentTime)*1000),underruns:this.underruns});
    }
    while(this.frames.length&&this.frames[0].at<=context.currentTime){
      const {image}=this.frames.shift()!;this.canvas.getContext('2d')!.drawImage(image,0,0,512,512);image.close();
    }
    while(this.acknowledgments.length&&this.acknowledgments[0].at<=context.currentTime){
      const {samples,epoch}=this.acknowledgments.shift()!;this.send({type:'played',samples,epoch});
    }
    if(!this.idle&&!this.frames.length&&!this.acknowledgments.length){this.idle=true;this.event('statechange','ready');}
  }
  async play() {
    if(!this.initialized||this.closed)return;
    await this.context!.resume();
    if(this.closed)return;
    await this.video.play();
    if(this.closed)return;
    if(this.context!.state!=='running')throw new Error('Enable audio playback to continue');
    this.send({type:'ready'});
  }
  createRecordingStream() {
    if(!this.context||!this.stream||this.closed)throw new Error('Playback is not ready to record');
    this.recordingDestination??=this.context.createMediaStreamDestination();
    return new MediaStream([...this.stream.getVideoTracks(),...this.recordingDestination.stream.getAudioTracks()]);
  }
  private clear() {
    for(const source of this.sources){source.onended=null;source.stop();source.disconnect();}this.sources.clear();
    for(const frame of this.frames)frame.image.close();this.frames=[];
    this.acknowledgments=[];this.end=0;
    this.lastSamples=0;this.turnEnds.clear();
    this.idle=true;
  }
  close() {
    if(this.closed)return;this.closed=true;
    this.requests.abort();
    clearTimeout(this.timeout);clearInterval(this.heartbeat);clearInterval(this.timer);
    this.clear();
    if(this.socket){
      this.socket.onopen=null;this.socket.onmessage=null;this.socket.onclose=null;
      this.socket.close();
    }
    if(this.context&&this.context.state!=='closed')void this.context.close().catch(()=>{});
    this.portrait?.close();this.portrait=undefined;
    this.stream?.getTracks().forEach(track=>track.stop());this.video.srcObject=null;this.video.muted=this.originalMuted;
    this.recordingDestination?.stream.getTracks().forEach(track=>track.stop());
  }
}
