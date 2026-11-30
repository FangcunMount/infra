"""Append to the sealed ServerC protection helpers for read-only post-dispatch triage."""
ORIGINAL = 'rm_outbox'
HISTORY = 'qs_rm_outbox_history'

OBSERVE = r'''
const digest=x=>require('crypto').createHash('sha256').update(EJSON.stringify(x,{relaxed:false})).digest('hex');
function good(database,cmd) {
  const r=database.runCommand(cmd);
  if (r.ok!==1) quit(4);
  return r;
}
const h=good(admin,{hello:1});
if(!h.isWritablePrimary||digest([h.setName,h.primary,h.topologyVersion.processId,h.electionId,h.setVersion])!==EXPECTED.primary)quit(5);
const a=good(admin,{connectionStatus:1,showPrivileges:true}).authInfo;
const grants=a.authenticatedUserPrivileges.map(r=>[JSON.stringify(r.resource),[...r.actions].sort()]);
grants.sort((x,y)=>x[0].localeCompare(y[0]));
if(a.authenticatedUsers.length!==1||digest([a.authenticatedUsers,grants])!==EXPECTED.account)quit(6);
const q=admin.getSiblingDB('qs');
const names=q.getCollectionInfos({name:{$in:['rm_outbox','qs_rm_outbox_history']}}).map(r=>r.name).sort();
const ops=admin.aggregate([
  {$currentOp:{allUsers:true}},
  {$match:{'command.renameCollection':{$in:['qs.rm_outbox','qs.qs_rm_outbox_history']}}}
],{maxTimeMS:1500}).toArray();
const s=good(admin,{replSetGetStatus:1});
const low=EXPECTED.before===null ? null : EJSON.deserialize(EXPECTED.before).ts;
const high=s.optimes.lastCommittedOpTime.ts;
const local=admin.getSiblingDB('local');
// Bound the scan by records before filtering. Sparse matches in the full oplog can time out.
const result=low===null ? {cursor:{firstBatch:[]}} : good(local,{find:'oplog.rs',filter:{},
  projection:{_id:0,ns:1,op:1,ui:1,ts:1,t:1,'o.renameCollection':1,'o.to':1,'o.dropTarget':1},
  sort:{$natural:-1},limit:512,batchSize:512,singleBatch:true,maxTimeMS:2000,readConcern:{level:'local'}});
const batch=result.cursor.firstBatch;
const entries=batch.filter(r=>r.op==='c' && ['qs.$cmd','admin.$cmd'].includes(r.ns) &&
  r.o?.renameCollection==='qs.rm_outbox' && r.o?.to==='qs.qs_rm_outbox_history' &&
  r.ts.compare(low)>0 && r.ts.compare(high)<=0).map(r=>({
  ts:r.ts,t:r.t,uuid:r.ui,
  noDropTarget:r.o.dropTarget===undefined||r.o.dropTarget===false
}));
print(JSON.stringify({names,active:ops.length,scanned:batch.length,committed:EJSON.serialize(s.optimes.lastCommittedOpTime,{relaxed:false}),
                      renames:EJSON.serialize(entries,{relaxed:false})}));
'''

def classify(original, current, consumed, response, observation, dispatch_attempted):
    if observation['active']:
        return 'hold-command-active'
    names = set(current) & {ORIGINAL, HISTORY}
    if names == {ORIGINAL}:
        if catalog_bytes(current) != catalog_bytes(original):
            return 'hold-protection-mismatch'
        if not consumed and not dispatch_attempted:
            return 'original-verified'
        if response and response['ok'] == 0 and not response['writeConcernError'] and not observation['renames']:
            return 'original-verified'
        return 'hold-command-outcome-unknown'
    if names != {HISTORY}:
        return 'hold-unexpected-layout'
    expected = dict(original)
    expected[HISTORY] = dict(expected.pop(ORIGINAL), name=HISTORY)
    if catalog_bytes(current) != catalog_bytes(expected):
        return 'hold-protection-mismatch'
    if not consumed:
        return 'hold-missing-consumption'
    entries = observation['renames']
    if len(entries) != 1 or entries[0].get('uuid') != original[ORIGINAL]['uuid'] or not entries[0]['noDropTarget']:
        return 'hold-missing-majority-rename'
    return 'history-ready-for-independent-review'


def capture():
    assert os.geteuid()==0 and Path('/etc/hostname').read_text().strip().lower()=='serverc'
    assert source() == PACKET['mongo_container_identity']
    baseline_bytes = (ROOT/'source.json').read_bytes()
    assert sha256(baseline_bytes).hexdigest() == PACKET['source_sha256']
    baseline = json.loads(baseline_bytes)
    assert baseline[ORIGINAL]['bson']['documents'] == 0 and HISTORY not in baseline
    consumed_path = ROOT/(OP+'.consumed')
    response_path = ROOT/'rename-response.json'
    consumed_bytes = consumed_path.read_bytes() if consumed_path.exists() else b''
    consumed = json.loads(consumed_bytes) if consumed_bytes else None
    response = json.loads(response_path.read_bytes()) if response_path.exists() else None
    if consumed:
        assert consumed['operation'] == OP and consumed['approval_sha256'] == PACKET['approval_sha256']
        assert consumed['window_sha256'] == PACKET['window_sha256']
        assert consumed['command'] == PACKET['command']
    else:
        assert response is None
    expected = {'primary':PACKET['primary_sha256'],'account':PACKET['account_sha256'],
                'before':consumed['before_rename_applied_optime'] if consumed else None}
    payload = (AUTH+'\nconst EXPECTED='+json.dumps(expected)+';\n'+OBSERVE).encode()

    def observe():
        return json.loads(docker('exec','-i',SOURCE_ID,'/usr/bin/mongosh','--nodb','--quiet','--norc',
                                 '--file','/dev/stdin',data=payload,timeout=10))

    first = observe()
    current = snapshot(SOURCE_ID, True, allow_empty=True)
    last = observe()
    assert source() == PACKET['mongo_container_identity']
    not_started_sha = PACKET.get('transport_not_started_sha256')
    if not_started_sha is not None and (consumed_path.exists() or consumed_path.is_symlink()
                                      or response_path.exists() or response_path.is_symlink()):
        outcome = 'hold-unexpected-transport-evidence'
    elif consumed_path.exists() != bool(consumed) or (consumed and consumed_path.read_bytes() != consumed_bytes):
        outcome = 'hold-consumption-changed-during-readback'
    elif first['active'] or last['active']:
        outcome = 'hold-command-active'
    elif first['names'] != last['names'] or set(last['names']) != set(current) & {ORIGINAL,HISTORY}:
        outcome = 'hold-layout-changed-during-readback'
    else:
        outcome = classify(baseline,current,consumed,response,last,PACKET['dispatch_attempted'])
    receipt = {'operation':OP,'outcome':outcome,'source_catalog_sha256':PACKET['source_sha256'],
               'observed_catalog_sha256':catalog_sha256(current),
               'consumed_sha256':sha256(consumed_bytes).hexdigest() if consumed else None,
               'response':response,'before':first,'after':last,'observed_at':stamp()}
    if not_started_sha is not None:
        receipt['transport_not_started_sha256'] = not_started_sha
    return receipt

print(json.dumps(capture()))
