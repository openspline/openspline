'use client';
import {useEffect,useRef,useState,type CSSProperties} from 'react';
import {AvatarConnection,type AvatarState,type PlaybackErrorCode,type PlaybackErrorEvent,type RefreshViewer,type SessionDescriptor} from '@openspline/browser';
export type {AvatarState,PlaybackErrorCode,RefreshViewer,SessionDescriptor};
export function useAvatar(session:SessionDescriptor,refreshViewer?:RefreshViewer){
  const videoRef=useRef<HTMLVideoElement>(null);const connection=useRef<AvatarConnection|null>(null);
  const [state,setState]=useState<AvatarState>('idle');const [failure,setFailure]=useState<{message:string;code:PlaybackErrorCode}>();const [blocked,setBlocked]=useState(false);
  const refresh=useRef(refreshViewer);
  const canRefresh=!!refreshViewer;
  useEffect(()=>{refresh.current=refreshViewer;},[refreshViewer]);
  useEffect(()=>{
    if(!videoRef.current)return;
    const next=new AvatarConnection(session,videoRef.current,
      canRefresh?(descriptor,signal)=>refresh.current!(descriptor,signal):undefined
    );
    connection.current=next;
    setFailure(undefined);
    setBlocked(false);
    const onState=(event:Event)=>{
      const state=(event as CustomEvent<AvatarState>).detail;
      setState(state);
      if(state==='reconnecting'||state==='ready'||state==='error')setBlocked(false);
    };
    next.addEventListener('statechange',onState);
    next.addEventListener('error',e=>{
      const {detail:message,code}=e as PlaybackErrorEvent;
      setFailure({message,code});
    });
    next.addEventListener('autoplayblocked',()=>setBlocked(true));
    void next.connect().catch(()=>{});
    return()=>{
      next.removeEventListener('statechange',onState);
      next.close();
      connection.current=null;
    };
  },[session.id,session.url,session.token,session.transport,session.expires_at,canRefresh]);
  return {videoRef,state,error:failure?.message,errorCode:failure?.code,blocked,play:async()=>{
    const current=connection.current;
    await current?.play();
    if(connection.current===current&&current?.state!=='reconnecting')setBlocked(false);
  }};
}
export function Avatar({session,refreshViewer,className,style,onStateChange,onError}:{session:SessionDescriptor;refreshViewer?:RefreshViewer;className?:string;style?:CSSProperties;onStateChange?:(state:AvatarState)=>void;onError?:(message:string,code:PlaybackErrorCode)=>void}){
  const {videoRef,state,error,errorCode,blocked,play}=useAvatar(session,refreshViewer);useEffect(()=>onStateChange?.(state),[state,onStateChange]);
  const notify=useRef(onError);
  useEffect(()=>{notify.current=onError;},[onError]);
  useEffect(()=>{if(error!==undefined&&errorCode)notify.current?.(error,errorCode);},[error,errorCode]);
  return <div className={className} style={{position:'relative',aspectRatio:'1',overflow:'hidden',borderRadius:'var(--avatar-radius, 20px)',background:'var(--avatar-background, #151715)',color:'var(--avatar-color, #eeeade)',...style}}>
    <video ref={videoRef} playsInline aria-label="Live avatar" style={{display:'block',width:'100%',height:'100%',objectFit:'cover'}}/>
    <span role="status" aria-live="polite" style={{position:'absolute',bottom:16,left:16,padding:'8px 12px',borderRadius:24,background:'#151715dd',font:'12px monospace'}}>{error??state}</span>
    {blocked&&<button onClick={()=>void play().catch(()=>{})} style={{position:'absolute',top:'45%',left:'25%',width:'50%',padding:12,border:0,borderRadius:24,background:'#d3ee83',color:'#172015'}}>Enable playback</button>}
  </div>;
}
