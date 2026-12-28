import shutil
import subprocess
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


class SellerJavascriptTests(SimpleTestCase):
    def test_explicit_save_and_publish_buttons_use_separate_endpoints(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required to execute the browser script')
        source = Path(settings.BASE_DIR) / 'static/js/ai_assistant/seller_product.js'
        harness = r"""
const vm = require('vm'), fs = require('fs'), assert = require('assert');
class Field {
  constructor(id='') { this.id=id; this.value=''; this.hidden=false; this.disabled=false; this.events={}; this.dataset={}; this.children=[]; this.classList={add(){},remove(){}}; }
  addEventListener(name, fn) { this.events[name]=fn; }
  appendChild(child) { this.children.push(child); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children=children; }
  add(child) { this.children.push(child); }
  focus() {}
}
const ids = ['sellerAssistant','sellerMessages','confirmDraft','saveDraft','sendMessage','sellerMessage','chooseImage','imageFile','draftCategory','editDraft','cancelDraft','assistantStatus','assistantError','draftFields','draftCurrency','draftStatus','draftImage','visualEvidence','manageProduct','sellerComposer','selectedImage','selectedPreview','selectedName','removeImage','uploadZone','newDraft'];
const nodes = Object.fromEntries(ids.map(id => [id,new Field(id)]));
const root=nodes.sellerAssistant;
root.dataset={draft:'/draft',start:'/start',save:'/save',publish:'/publish',confirm:'/legacy-confirm',cancel:'/cancel',chat:'/chat',upload:'/upload',maxMb:'10'};
root.querySelector=()=>({value:'csrf'}); root.querySelectorAll=()=>Object.values(nodes);
const initial={id:7,revision:3,status:'ready_for_confirmation',data:{name:'Headphones'},extracted_data:{},messages:[],response:'Review',categories:[],currency:'USD',ready_for_confirmation:true,can_publish_saved:false,image_url:null,busy:false};
const calls=[];
const context={document:{getElementById:id=>nodes[id],createElement:()=>new Field()},
  Option:class extends Field { constructor(label,value){super();this.textContent=label;this.value=value;} },
  FormData:class {}, URL:{revokeObjectURL(){}}, setTimeout(){},
  fetch:async(url,options)=>{
    calls.push({url,options});
    const saved=url==='/save', published=url==='/publish';
    const draft=structuredClone(initial);
    if(saved||published)Object.assign(draft,{revision:saved?4:5,status:saved?'saved_as_product_draft':'created',ready_for_confirmation:false,can_publish_saved:saved,product_id:1,manage_url:'/products/manage/'});
    return {ok:true,status:200,headers:{get:()=> 'application/json'},json:async()=>({draft})};
  }};
vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),context);
(async()=>{
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(calls.map(c=>c.url),['/draft']);
  assert.equal(nodes.saveDraft.disabled,false);
  await nodes.saveDraft.events.click();
  assert.equal(calls.at(-1).url,'/save');
  assert.equal(JSON.parse(calls.at(-1).options.body).revision,3);
  assert.equal(nodes.saveDraft.disabled,true);
  assert.equal(nodes.confirmDraft.disabled,false);
  assert.equal(nodes.sellerMessage.disabled,true);
  await nodes.confirmDraft.events.click();
  assert.equal(calls.at(-1).url,'/publish');
  assert.equal(JSON.parse(calls.at(-1).options.body).revision,4);
  assert.equal(nodes.confirmDraft.disabled,true);
  assert(!calls.some(call=>call.url==='/legacy-confirm'));
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
        result = subprocess.run([node, '-e', harness, str(source)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
