"""ServerC scoped Mongo protection. Writes only the named archive and isolated restore."""
from datetime import datetime,timezone
from hashlib import file_digest,sha256
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys
from time import monotonic,sleep

OP=sys.argv[1]; MODE=sys.argv[2]; assert re.fullmatch(r'f06-mongo-\d{8}t\d{6}z',OP)
ROOT=Path('/var/lib/fangcun-m5-protection')/OP
SOURCE_ID='isolated-fixture'
IMAGE='isolated-fixture'
NAME=OP+'-restore'; LABEL='org.fangcunmount.f06.mongo-restore'
ARCHIVE='qs-mongo.archive.gz'
URI='mongodb://127.0.0.1:27017/?directConnection=true&readConcernLevel=majority'
CONFIG=r'''const u = process.env.MONGO_INITDB_ROOT_USERNAME;
const p = process.env.MONGO_INITDB_ROOT_PASSWORD;
if (!u || !p) quit(6);
print(JSON.stringify({uri:"mongodb://"+encodeURIComponent(u)+"@127.0.0.1:27017/?authSource=admin&directConnection=true&readConcernLevel=majority", password:p}));'''
AUTH=r'''const admin = new Mongo("mongodb://127.0.0.1:27017/?directConnection=true").getDB("admin");
if (!admin.auth(process.env.MONGO_INITDB_ROOT_USERNAME,process.env.MONGO_INITDB_ROOT_PASSWORD).ok) quit(6);'''
NO_AUTH=r'''const admin = new Mongo("mongodb://127.0.0.1:27017/?directConnection=true").getDB("admin");'''
SNAPSHOT=r'''const db=admin.getSiblingDB("qs");
const initial=admin.runCommand({hello:1});
if (!initial.isWritablePrimary || db.version()!=="7.0.31") quit(7);
const rows=db.getCollectionInfos().filter(e=>e.name!=="system.profile").sort((a,b)=>a.name.localeCompare(b.name)).map(e=>({
name:e.name,type:e.type,uuid:e.info.uuid,options:e.options||{},indexes:db.getCollection(e.name).getIndexes().sort((a,b)=>a.name.localeCompare(b.name))}));
const final=admin.runCommand({hello:1});
if(EJSON.stringify(initial.topologyVersion.processId)!==EJSON.stringify(final.topologyVersion.processId)||!final.isWritablePrimary) quit(8);
print(EJSON.stringify(rows,{relaxed:false}));'''

def docker(*args,timeout=20,data=None,stdin=None,stdout=subprocess.PIPE):
    result=subprocess.run(['docker',*args],timeout=timeout,input=data,stdin=stdin,stdout=stdout,stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError(f'Docker {args[0]} failed with code {result.returncode}, raw output withheld')
    return result.stdout

def who(cid):
    row,=json.loads(docker('inspect','--type','container',cid));return row

def source():
    item=who(SOURCE_ID)
    assert item['Name']=='/mongo' and item['Image']==IMAGE and item['State']['Running']
    assert item['State']['Health']['Status']=='healthy'
    return [item['Id'],item['Image'],item['State']['StartedAt'],item['RestartCount']]

def restore_guard(cid):
    item=who(cid); host=item['HostConfig']
    assert item['Id']!=SOURCE_ID and item['Image']==IMAGE and item['Name']=='/'+NAME
    assert item['Config']['Labels'][LABEL]==OP and host['NetworkMode']=='none'
    assert not host['Privileged'] and not host['PortBindings'] and not host['Binds']
    assert host['Memory']==768*1024*1024 and set(host['Tmpfs'])=={'/data/db','/data/configdb'}
    assert not any(v['Type'] in ('bind','volume') for v in item['Mounts'])
    return item

def read_source(*args,stdout=subprocess.PIPE,timeout=40):
    # The authenticated URI and password travel only through the pipe inside the original Mongo container.
    script='set -euo pipefail\n/usr/bin/mongosh --nodb --quiet --norc --eval "$1" | { shift; /usr/bin/mongodump --config=/dev/stdin "$@"; }'
    return docker('exec',SOURCE_ID,'/bin/bash','-c',script,'f06-protect',CONFIG,*args,timeout=timeout,stdout=stdout)

def calculate_bson(buf):
    hashes=[];offset=0
    while offset<len(buf):
        length,=struct.unpack_from('<i',buf,offset); end=offset+length
        assert length>=5 and end<=len(buf) and buf[end-1]==0
        hashes.append(sha256(buf[offset:end]).digest()); offset=end
    return {'documents':len(hashes),'bytes':len(buf),'sha256':sha256(b''.join(sorted(hashes))).hexdigest()}

def snapshot(cid, production, *, allow_empty=False):
    probe=((AUTH if production else NO_AUTH)+SNAPSHOT).encode()
    rows=json.loads(docker('exec','-i',cid,'/usr/bin/mongosh','--nodb','--quiet','--norc','--file','/dev/stdin',data=probe))
    assert len(rows)<=64 and (allow_empty or rows)
    for row in rows:
        name=row['name']; assert re.fullmatch(r'[a-zA-Z0-9_.-]{1,120}',name) and row['type']=='collection'
        args=('--db=qs','--collection='+name,'--out=-','--quiet')
        data=read_source(*args) if production else docker('exec',cid,'/usr/bin/mongodump','--uri='+URI,*args,timeout=40)
        assert len(data)<=64_000_000
        row['bson']=calculate_bson(data)
    assert len({r['name'] for r in rows})==len(rows)
    return {row['name']:row for row in rows}

def fsync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)

def save(name,obj):
    with (ROOT/name).open('xb') as stream:
        stream.write((json.dumps(obj,indent=2)+'\n').encode());stream.flush();os.fsync(stream.fileno())
    fsync_dir(ROOT)

def lookup_file(name):
    file=ROOT/name
    with file.open('rb') as stream:
        return {'bytes':file.stat().st_size,'sha256':file_digest(stream,'sha256').hexdigest()}

def wait_probe(cid,command):
    until=monotonic()+34
    while monotonic()<until:
        result=subprocess.run(['docker','exec',cid,'/usr/bin/mongosh','--norc','--quiet','--eval',command],capture_output=True,timeout=5)
        if not result.returncode: return
        sleep(0.7)
    raise TimeoutError('isolated restore readiness')

def stamp():return datetime.now(timezone.utc).isoformat()


def main():
    assert os.geteuid()==0 and Path('/etc/hostname').read_text().strip().lower()=='serverc'
    os.umask(0o077)
    identity=source()
    if MODE=='preflight':
        sample=read_source('--db=qs','--collection=rm_outbox','--out=-','--quiet')
        assert not sample and source()==identity
        print(json.dumps({'authenticated_zero_bson_bytes':True,'read_only':True}));return
    assert MODE in ('protect','restore')
    if not ROOT.parent.exists():
        ROOT.parent.mkdir(mode=0o700);fsync_dir(ROOT.parent.parent)
    assert ROOT.parent==ROOT.parent.resolve() and ROOT.parent.stat().st_uid==0 and stat.S_IMODE(ROOT.parent.stat().st_mode)==0o700
    if MODE=='protect':
        ROOT.mkdir(mode=0o700);fsync_dir(ROOT.parent)
        baseline=snapshot(SOURCE_ID,True)
        assert baseline['rm_outbox']['bson']['documents']==0 and 'qs_rm_outbox_history' not in baseline
        assert len(baseline['rm_outbox']['indexes'])==6
        with (ROOT/ARCHIVE).open('xb') as stream:
            read_source('--db=qs','--excludeCollection=system.profile','--numParallelCollections=2','--archive','--gzip','--quiet',stdout=stream,timeout=80)
            stream.flush();os.fsync(stream.fileno())
        assert source()==identity
        save('source.json',baseline)
        out={'operation':OP,'site':'ServerC','archive':lookup_file(ARCHIVE),'source_catalog':lookup_file('source.json'),
             'collections':len(baseline),'indexes':sum(len(r['indexes']) for r in baseline.values()),
             'documents':sum(r['bson']['documents'] for r in baseline.values()),'fsynced':True,'observed_at':stamp()}
        save('serverc-readback.json',out);print(json.dumps(out));return
    trusted=json.loads((ROOT/'serverc-readback.json').read_bytes())
    assert trusted['archive']==lookup_file(ARCHIVE) and trusted['source_catalog']==lookup_file('source.json')
    original=json.loads((ROOT/'source.json').read_bytes())
    started=monotonic()
    cid=docker('create','--name',NAME,'--label',f'{LABEL}={OP}','--pull','never','--platform','linux/amd64',
               '--network','none','--memory','768m','--cpus','1','--tmpfs','/data/db:size=512m',
               '--tmpfs','/data/configdb:size=64m',IMAGE,'mongod','--bind_ip','127.0.0.1','--replSet','f06restore',
               '--wiredTigerCacheSizeGB','0.25',timeout=25).decode().strip()
    assert re.fullmatch(r'[a-f0-9]{64}',cid)
    try:
        restore_guard(cid);docker('start',cid)
        wait_probe(cid,'quit(db.adminCommand({ping:1}).ok===1?0:1)')
        docker('exec',cid,'/usr/bin/mongosh','--norc','--quiet','--eval',
               "quit(rs.initiate({_id:'f06restore',members:[{_id:0,host:'127.0.0.1:27017'}]}).ok===1?0:1)")
        wait_probe(cid,"quit(db.hello().isWritablePrimary&&db.version()==='7.0.31'?0:1)")
        assert not snapshot(cid,False,allow_empty=True)
        version=docker('exec',cid,'/usr/bin/mongorestore','--version').decode()
        assert re.search(r'(?m)^mongorestore version: 100\.16\.0$',version)
        with (ROOT/ARCHIVE).open('rb') as file:
            docker('exec','-i',cid,'/usr/bin/mongorestore','--host=127.0.0.1','--archive','--gzip','--nsInclude=qs.*',
                   '--drop','--preserveUUID','--objcheck','--stopOnError','--writeConcern={"w":"majority","j":true}',
                   '--quiet',stdin=file,timeout=80)
        restored=snapshot(cid,False)
        assert original==restored
        for key in original:
            # Equality of JSON objects alone would lose index key order.
            for a,b in zip(original[key]['indexes'],restored[key]['indexes'],strict=True):
                assert list(a['key'].items())==list(b['key'].items())
        item=restore_guard(cid)
        assert not item['State']['OOMKilled'] and source()==identity
        save('restored.json',restored)
        out={'operation':OP,'archive':trusted['archive'],'source_catalog':trusted['source_catalog'],
             'restored_catalog':lookup_file('restored.json'),'restored_at':stamp(),
             'seconds':round(monotonic()-started,3),'recovery_verified':True,'restore_production_write':False,
             'restore':{'operation':OP,'archive_sha256':trusted['archive']['sha256'],'network_mode':'none',
                        'published_ports':[],'host_data_mounts':[],'fresh_database':True,'tool_version':'100.16.0',
                        'image_id':item['Image'],'container_id':cid}}
        save('recovery.json',out)
        print(json.dumps(out))
    finally:
        if restore_guard(cid)['State']['Running']:docker('stop','--time','12',cid,timeout=20)
        docker('container','rm',cid)
        save('cleanup.json',{'operation':OP,'isolated_container':cid,'removed':True,'at':stamp()})
