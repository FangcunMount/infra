# Appended to the reviewed ServerC protection helpers, never sent without separate signoff.
WINDOW_CUTOFF = datetime.fromisoformat(PACKET['expires'])
assert datetime.now(timezone.utc)<WINDOW_CUTOFF
assert os.geteuid()==0 and Path('/etc/hostname').read_text().strip().lower()=='serverc'
assert re.fullmatch('[a-f0-9]{64}',PACKET['approval_sha256'])
assert not (ROOT/(OP+'.consumed')).exists(), 'approval already consumed'
reviewed_window = (ROOT/'review/window.json').read_bytes()
assert PACKET['window_sha256']==sha256(reviewed_window).hexdigest()
window = json.loads(reviewed_window)
assert window['operation'] == OP
assert WINDOW_CUTOFF <= datetime.fromisoformat(window['latest_forward_start']), 'approval exceeds the reviewed forward cutoff'
assert PACKET['site_sha256']==lookup_file('review/site.json')['sha256']
proof=(ROOT/'review/backup-proof.json').read_bytes()
assert PACKET['backup_proof_sha256']==sha256(proof).hexdigest()
source_catalog=(ROOT/'source.json').read_bytes()
assert json.loads(proof)['input_bytes_sha256']['source']==sha256(source_catalog).hexdigest()
orig=json.loads(source_catalog)
assert 'qs_rm_outbox_history' not in orig and orig['rm_outbox']['bson']['documents']==0
assert PACKET['archive_sha256']==lookup_file(ARCHIVE)['sha256']
assert source()==PACKET['mongo_container_identity']
original=orig['rm_outbox']; command=PACKET['command']
assert command=={'renameCollection':'qs.rm_outbox','to':'qs.qs_rm_outbox_history','dropTarget':False,
                 'writeConcern':{'w':'majority','j':True,'wtimeout':5000},'maxTimeMS':1000,'comment':OP}
check_code=r'''
const crypto=require('crypto');
const digest=x=>crypto.createHash('sha256').update(EJSON.stringify(x,{relaxed:false})).digest('hex');
function good(database,cmd){const result=database.runCommand(cmd);if(result.ok!==1)quit(4);return result;}
const h=good(admin,{hello:1});
if(!h.isWritablePrimary||digest([h.setName,h.primary,h.topologyVersion.processId,h.electionId,h.setVersion])!==EXPECTED.primary)quit(5);
const a=good(admin,{connectionStatus:1,showPrivileges:true}).authInfo;
const grants=a.authenticatedUserPrivileges.map(r=>[JSON.stringify(r.resource),[...r.actions].sort()]);grants.sort((x,y)=>x[0].localeCompare(y[0]));
if(a.authenticatedUsers.length!==1||digest([a.authenticatedUsers,grants])!==EXPECTED.account)quit(6);
const b=admin.getSiblingDB('qs');
const rows=b.getCollectionInfos({name:{$in:['rm_outbox','qs_rm_outbox_history']}});
if(rows.length!==1||rows[0].name!=='rm_outbox'||rows[0].type!=='collection')quit(7);
const uuid=EJSON.serialize(rows[0].info.uuid,{relaxed:false}).$binary;
if(uuid.subType!=='04'||uuid.base64!==EXPECTED.uuid)quit(8);
const empty=good(b,{find:'rm_outbox',filter:{},limit:1,singleBatch:true,maxTimeMS:1500,readConcern:{level:'majority'}});
if(empty.cursor.firstBatch.length!==0)quit(9);
const indexes=good(b,{listIndexes:'rm_outbox',cursor:{batchSize:32}}).cursor.firstBatch.sort((x,y)=>x.name.localeCompare(y.name));
if(EJSON.stringify(indexes,{relaxed:false})!==JSON.stringify(EXPECTED.indexes))quit(10);
'''
expected={'primary':PACKET['primary_sha256'],'account':PACKET['account_sha256'],'uuid':original['uuid']['$binary']['base64'],'indexes':original['indexes']}
js=(AUTH+'\nconst EXPECTED='+json.dumps(expected,separators=(',',':'))+';\n'+check_code).encode()
# The first fresh connection is read-only. An expired approval cannot be consumed.
before_rename_applied_optime=json.loads(docker('exec','-i',SOURCE_ID,'/usr/bin/mongosh','--nodb','--quiet','--norc','--file','/dev/stdin',data=js + b'print(EJSON.stringify(good(admin,{replSetGetStatus:1}).optimes.appliedOpTime,{relaxed:false}));'))
assert datetime.now(timezone.utc)<WINDOW_CUTOFF
save(OP+'.consumed',{'operation':OP,'approval_sha256':PACKET['approval_sha256'],'window_sha256':PACKET['window_sha256'],
                    'command':command,'before_rename_applied_optime':before_rename_applied_optime,'persisted_before_dispatch_at':stamp()})
cutoff_ms=int(WINDOW_CUTOFF.timestamp()*1000)
exec_code=js+(f'if(Date.now()>={cutoff_ms})quit(11); '
    'const result=admin.runCommand('+json.dumps(command)+'); '\
    'print(JSON.stringify({ok:result.ok,code:result.code||0,writeConcernError:!!result.writeConcernError}));').encode()
result=json.loads(docker('exec','-i',SOURCE_ID,'/usr/bin/mongosh','--nodb','--quiet','--norc','--file','/dev/stdin',data=exec_code,timeout=12))
save('rename-response.json',result)
print(json.dumps(result))
