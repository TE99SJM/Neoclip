const {readFileSync} = require('node:fs');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = readFileSync(`${__dirname}/../app/web/index.html`, 'utf8');
const list = {children: [], set innerHTML(v) { this.children = []; }, appendChild(v) {this.children.push(v);}};
let removed, opened;
const row = () => ({buttons: {}, querySelector(sel) { return this.buttons[sel] ||= {}; }});
const ctx = {
    document: {getElementById: () => list, createElement: row},
    escapeHtml: s => s, formatTime: s => s, removeClip: (...args) => {removed=args;},
    openClipEditor: (...args) => {opened=args;},
};
vm.createContext(ctx);
vm.runInContext(html.slice(html.indexOf('    let renderedQueueSignature'), html.indexOf('    async function startRender()')), ctx);
const clip = {id: 'stable-id', name:'Shared clip', start_s:1,end_s:2};
ctx.renderClipQueue({source_path:'a.mp4',clips:[clip]});
const first = list.children[0];
ctx.renderClipQueue({source_path:'a.mp4',clips:[clip]});
assert.equal(list.children[0], first, 'unchanged polling does not rebuild controls');
first.querySelector('.clip-remove').onclick();
assert.deepEqual(removed, [0, 'stable-id']);
first.querySelector('.clip-open').onclick();
assert.equal(opened[0].id, 'stable-id', 'clicking a queued clip opens its editor');
assert.equal(opened[1], 'a.mp4');
ctx.renderClipQueue({source_path:'a.mp4',clips:[clip,{...clip,id:'second', audio_only:true}]});
assert.equal(list.children.length,2, 'other app additions appear');
assert.match(list.children[1].className, /^clip$/);
// Audio-only clips are labelled; clips in the active render are locked.
vm.runInContext("renderLockedClipIds = new Set(['stable-id'])", ctx);
ctx.renderClipQueue({source_path:'a.mp4',clips:[clip,{...clip,id:'second', audio_only:true}]});
assert.match(list.children[0].className, /locked/);
assert.doesNotMatch(list.children[1].className, /locked/);
ctx.renderClipQueue({source_path:'b.mp4',clips:[]});
assert.equal(list.children.length,0);
const queueBlock = html.slice(html.indexOf('    function renderClipQueue'), html.indexOf('    async function startRender()'));
assert.match(queueBlock, /badge audio">Audio only/);
assert.match(queueBlock, /Rendering — locked/);
console.log('Shared queue refresh keeps unchanged controls, removes by stable ID, opens the editor, labels audio-only and locks rendering clips');
