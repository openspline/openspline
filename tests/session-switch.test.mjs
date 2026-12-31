import test from 'node:test';
import assert from 'node:assert/strict';
import {AvatarConnection} from '../packages/browser/dist/index.js';
import {registerAvatarElement} from '../packages/browser/dist/element.js';

const session=id=>({id,url:'http://localhost',token:'t'});
const settle=()=>new Promise(resolve=>setImmediate(resolve));

function mockGlobals(t,globals){
  for(const [key,value] of Object.entries(globals)){
    const original=Object.getOwnPropertyDescriptor(globalThis,key);
    Object.defineProperty(globalThis,key,{value,configurable:true,writable:true});
    t.after(()=>{if(original)Object.defineProperty(globalThis,key,original);else delete globalThis[key];});
  }
}

// Minimal DOM surfaces for the custom element, with connections that settle on demand.
function setup(t){
  const defined=new Map();
  mockGlobals(t,{
    window:{},
    customElements:{get:name=>defined.get(name),define:(name,type)=>defined.set(name,type)},
    HTMLElement:class extends EventTarget{
      isConnected=true;
      attachShadow(){
        this.parts={video:{srcObject:null},'[role=status]':{textContent:'Ready to connect'},button:{hidden:true}};
        return {innerHTML:'',querySelector:selector=>this.parts[selector]};
      }
    }
  });
  const connections=[];
  t.mock.method(AvatarConnection.prototype,'connect',async function(){connections.push(this);this.status('connecting');});
  t.mock.method(AvatarConnection.prototype,'play',function(){
    return new Promise((resolve,reject)=>{this.allow=resolve;this.block=reject;});
  });
  registerAvatarElement();
  const element=new (defined.get('openspline-avatar'))();
  const states=[];
  element.addEventListener('statechange',event=>states.push(event.detail));
  element.session=session('first');
  return {element,connections,states,button:element.parts.button,status:element.parts['[role=status]']};
}

test('switching sessions clears the prompt and reports only the new session',t=>{
  const {element,connections,states,button}=setup(t);
  connections[0].dispatchEvent(new Event('autoplayblocked'));
  assert.equal(button.hidden,false);
  element.session=session('second');
  assert.equal(button.hidden,true);
  assert.deepEqual(states,['connecting','connecting']);
  connections[0].dispatchEvent(new Event('autoplayblocked'));
  assert.equal(button.hidden,true);
});

test('a late playback attempt cannot change the new session controls',async t=>{
  for(const outcome of ['allow','block'])await t.test(outcome,async t=>{
    const {element,connections,button,status}=setup(t);
    button.onclick();
    element.session=session('second');
    connections[1].dispatchEvent(new Event('autoplayblocked'));
    connections[0][outcome](new Error('old'));
    await settle();
    assert.equal(button.hidden,false);
    assert.equal(status.textContent,'connecting');
  });
});

test('a late playback attempt cannot change a removed element',async t=>{
  const {element,connections,button,status}=setup(t);
  connections[0].dispatchEvent(new Event('autoplayblocked'));
  button.onclick();
  element.disconnectedCallback();
  connections[0].block(new Error('late'));
  await settle();
  assert.equal(button.hidden,true);
  assert.equal(status.textContent,'disconnected');
});

test('closing while the WebRTC answer is applied starts no timers or playback',async t=>{
  let answered;
  const pending=new Promise(resolve=>{answered=resolve;});
  let applying=false;
  mockGlobals(t,{
    MediaStream:class{getTracks(){return [];}},
    RTCPeerConnection:class{
      iceGatheringState='complete';
      addTransceiver(){}
      createDataChannel(){return {};}
      async createOffer(){return {};}
      async setLocalDescription(){}
      async setRemoteDescription(){applying=true;await pending;}
      close(){}
    }
  });
  t.mock.method(globalThis,'fetch',async()=>new Response('{}'));
  const intervals=t.mock.method(globalThis,'setInterval',()=>0);
  const video={srcObject:null,muted:false,play:t.mock.fn(async()=>{})};
  const connection=new AvatarConnection(session('first'),video);
  const play=t.mock.method(connection,'play');
  const connecting=connection.connect();
  while(!applying)await settle();
  connection.close();
  const next=video.srcObject={};
  answered();
  await connecting;
  assert.equal(intervals.mock.callCount(),0);
  assert.equal(play.mock.callCount(),0);
  assert.equal(video.play.mock.callCount(),0);
  assert.equal(video.srcObject,next);
  assert.equal(connection.state,'disconnected');
});
