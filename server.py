import os, re, datetime, io, json, hashlib, mimetypes
from flask import Flask, request, jsonify, send_from_directory
from werkzeug.exceptions import HTTPException
from google.cloud import firestore
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from google.oauth2.credentials import Credentials as OAuthCredentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from googleapiclient.errors import HttpError

app=Flask(__name__,static_folder=None)
EXPECTED_PROJECT='arnolds-appraisal-test'
client=firestore.Client(project=EXPECTED_PROJECT)
AUDIENCE=os.environ.get('IAP_AUDIENCE','')
COLLECTION_PREFIX='test_'
ALLOWED_DOMAIN=os.environ.get('ALLOWED_DOMAIN','arnoldsinc.com').lower()
BOOTSTRAP_ADMIN=os.environ.get('BOOTSTRAP_ADMIN_EMAIL','').lower()
STORES=['St. Cloud','St. Martin','Kimball','Glencoe','Willmar','Mankato','Alden','Eyota']
ROLES=['Salesperson','Store Admin','Store Manager','System Admin']

def collection(name): return client.collection(COLLECTION_PREFIX+name)
def stores_for(cfg=None):
    return (cfg if cfg is not None else catalog()).get("stores", STORES)

def fail(message,code=400): return jsonify(error=message),code

def identity():
    if not AUDIENCE: raise PermissionError('IAP_AUDIENCE is not configured')
    token=request.headers.get('X-Goog-IAP-JWT-Assertion','')
    if not token: raise PermissionError('IAP identity missing; use the protected Cloud Run URL')
    try:
        claims=id_token.verify_token(token,Request(),audience=AUDIENCE,certs_url='https://www.gstatic.com/iap/verify/public_key')
    except ValueError as exc:
        raise PermissionError('Invalid IAP identity') from exc
    if claims.get('iss') != 'https://cloud.google.com/iap': raise PermissionError('Invalid IAP issuer')
    email=str(claims.get('email','')).lower()
    if not email.endswith('@'+ALLOWED_DOMAIN): raise PermissionError('Company Google account required')
    return email

def user():
    email=identity()
    doc=collection('users').document(email).get()
    if doc.exists:
        u=doc.to_dict()
        if u.get('role') not in ROLES: raise PermissionError('Invalid account role')
        if u.get('renamedTo') or not u.get('active',False): raise PermissionError('Account disabled')
    elif email==BOOTSTRAP_ADMIN:
        u={'email':email,'name':email.split('@')[0],'role':'System Admin','locations':stores_for(),'active':True}
        collection('users').document(email).set(u)
    else: raise PermissionError('Account is not provisioned in TEST')
    u['email']=email
    # Existing bootstrap users also receive these defaults; other employees
    # use their configured Firestore user profile values.
    if email==BOOTSTRAP_ADMIN:
        if email == 'zkaczmarek@arnoldsinc.com' and u.get('name') in (None, '', 'zkaczmarek'):
            u['name']='Zach Kaczmarek'
        u.setdefault('homeStore','Glencoe')
        u.setdefault('dmsInitials','ZK1')
    return u

def owns(u,r):
    return r.get('salesEmail','').lower() in [u['email']]+u.get('previousEmails',[])

def visible(u,r):
    return u['role']=='System Admin' or (r.get('store') in u.get('locations',[]) and (u['role'] in ('Store Admin','Store Manager') or (u['role']=='Salesperson' and owns(u,r))))

def editable(u,r):
    return u['role']=='System Admin' or (r.get('store') in u.get('locations',[]) and (u['role'] in ('Store Admin','Store Manager') or (u['role']=='Salesperson' and owns(u,r))))

@app.errorhandler(PermissionError)
def forbidden(e):return fail(str(e),403)
@app.errorhandler(HTTPException)
def http_error(e):
    response = e.get_response()
    response.set_data(json.dumps({"error": e.name}))
    response.content_type = "application/json"
    return response

@app.errorhandler(Exception)
def unexpected(e):
    app.logger.exception('Request failed')
    return fail('Server request failed. Check Cloud Run logs.',500)

@app.get('/')
def index():
    try:
        user()
    except PermissionError:
        return restricted_page(True),403
    except Exception:
        app.logger.exception('Application authorization unavailable')
        return restricted_page(False),503
    return send_from_directory('.', 'index.html')

def restricted_page(denied):
    title = 'Access Denied' if denied else 'Appraisal System Unavailable'
    message = ('Your account is not authorized to access Arnold’s Equipment Appraisal System.' if denied else 'We could not verify your access. Please try again later.')
    return f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title><body style="font:16px Arial;background:#f4f4f4;margin:0"><header style="background:white;border-bottom:4px solid #b51c22;padding:24px"><strong>ARNOLD’S | Equipment Appraisal System</strong></header><main style="max-width:600px;margin:48px auto;padding:28px;background:white;border-radius:12px"><h1>{title}</h1><p>{message}</p><p>Contact IT: <a href="mailto:itadmin@arnoldsinc.com">itadmin@arnoldsinc.com</a></p><p>Version 1.0.0</p></main></body></html>'''

@app.after_request
def prevent_sensitive_cache(response):
    response.headers['Cache-Control']='no-store, private'
    return response

def base_forms():
    with open(os.path.join(os.path.dirname(__file__),'index.html'),encoding='utf-8') as f:
        raw=f.read().split('const FORMS=',1)[1]
    return json.JSONDecoder().raw_decode(raw)[0]

def catalog(ref=None,tx=None):
    ref=ref or collection('form_config').document('published')
    snap=ref.get(transaction=tx) if tx else ref.get()
    return snap.to_dict() if snap.exists else {'revision':0,'forms':base_forms(),'labels':{}}

@app.put('/api/form-catalog')
def publish_catalog():
    u=employee_admin()
    body=request.get_json(silent=True) or {}
    forms=body.get('forms'); labels=body.get('labels')
    if not isinstance(forms,list) or not isinstance(labels,dict) or not forms or len(forms)>150:return fail('Invalid catalog')
    if len(json.dumps(forms,ensure_ascii=False).encode())>700000:return fail('Catalog too large')
    if any(not isinstance(f,dict) or not isinstance(f.get('title'),str) or not f['title'].strip() or not isinstance(f.get('rows'),list) or any(not isinstance(r,dict) or not isinstance(r.get('label'),str) for r in f['rows']) for f in forms):return fail('Invalid form definition')
    keys={'date','stock','desc','location','salesinitials','asking','make','model','year','serial','trade','purchased','unitloc'}
    if any(k not in keys or not isinstance(v,str) or not v.strip() or len(v)>80 for k,v in labels.items()):return fail('Invalid shared labels')
    ref=collection('form_config').document('published')
    @firestore.transactional
    def commit(tx):
        old=catalog(ref,tx)
        if body.get('revision')!=old['revision']:return None
        if len(forms)<len(old['forms']):raise ValueError('Existing form indexes cannot be removed')
        fields=body.get('sharedFields',old.get('sharedFields',[]))
        if not isinstance(fields,list) or len(fields)>50:raise ValueError('Invalid shared fields')
        seen=set()
        for f in fields:
            if not isinstance(f,dict) or not re.fullmatch(r'shared_[a-f0-9]{32}',str(f.get('key',''))) or f['key'] in seen or not isinstance(f.get('label'),str) or not f['label'].strip() or len(f['label'])>100 or f.get('type') not in ('text','longtext','number','date','dropdown','radio','checkboxes','yesno') or type(f.get('required')) is not bool:raise ValueError('Invalid shared field')
            seen.add(f['key'])
            opts=f.get('options',[])
            if not isinstance(opts,list) or len(opts)>50 or any(not isinstance(o,str) or not o.strip() or len(o)>100 for o in opts) or (f['type'] in ('dropdown','radio','checkboxes') and not opts):raise ValueError('Invalid shared choices')
        builtins=body.get('builtInFields',old.get('builtInFields'))
        if builtins is not None:
            if not isinstance(builtins,list) or len(builtins)!=len(keys) or any(not isinstance(f,dict) for f in builtins) or {f.get('key') for f in builtins}!=keys:raise ValueError('Invalid built-in fields')
            for f in builtins:
                if not isinstance(f.get('label'),str) or not f['label'].strip() or len(f['label'])>80 or f.get('type') not in ('text','longtext','number','date','dropdown','radio','checkboxes','yesno') or type(f.get('required')) is not bool or type(f.get('hidden')) is not bool:raise ValueError('Invalid built-in field')
                opts=f.get('options',[])
                if not isinstance(opts,list) or len(opts)>50 or any(not isinstance(o,str) or not o.strip() or len(o)>100 for o in opts) or (f['type'] in ('dropdown','radio','checkboxes') and not opts):raise ValueError('Invalid built-in choices')
                if f['key']=='location' and f['type'] not in ('text','dropdown','radio'):raise ValueError('Location must use a single authorized store')
        stores=stores_for(old)
        if builtins is not None:
            loc=next(f for f in builtins if f['key']=='location')
            if loc['type']=='text':loc['type']='dropdown';loc['options']=stores
            proposed=loc.get('options',[])
            if not isinstance(proposed,list) or len(proposed)>50 or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .&'-]{0,59}",x) or x!=x.strip() or x in ('.','..') for x in proposed) or len({x.casefold() for x in proposed})!=len(proposed) or not set(stores).issubset(proposed):raise ValueError('Locations may be added, but existing names must be retained')
            stores=proposed
        new={'stores':stores,'builtInFields' :builtins,'sharedFields':fields,'revision':old['revision']+1,'forms':forms,'labels':labels,'publishedBy':u['email'],'publishedAt':datetime.datetime.now(datetime.timezone.utc).isoformat()}
        tx.set(collection('form_versions').document(str(old['revision'])),old)
        tx.set(ref,new)
        return new
    try: result=commit(client.transaction())
    except ValueError as e:return fail(str(e))
    return jsonify(result) if result else fail('Catalog changed; reload before publishing',409)

@app.get('/api/bootstrap')
def bootstrap():
    u=user()
    records=[s.to_dict() for s in collection('records').stream() if visible(u,s.to_dict())]
    cfg=catalog()
    cfg["stores"]=stores_for(cfg)
    if u["role"]=="System Admin":u["locations"]=cfg["stores"]
    return jsonify(user=u,records=records,catalog=cfg)

def employee_admin():
    u=user()
    if u['role']!='System Admin': raise PermissionError('System Admin required')
    return u

@app.get('/api/employees')
def employees():
    employee_admin()
    rows=[]
    for doc in collection('users').stream():
        d=doc.to_dict(); d['email']=doc.id
        if d.get('renamedTo'): continue
        rows.append({k:d.get(k) for k in ('email','name','role','locations','homeStore','dmsInitials','active')})
    return jsonify(employees=rows)

@app.route('/api/employees/<email>',methods=['PUT','POST'])
def save_employee(email):
    actor=employee_admin(); email=email.lower().strip()
    b=request.get_json(silent=True)
    if not isinstance(b,dict): return fail('Invalid employee data')
    if not re.fullmatch(r'[a-z0-9._+-]+@'+re.escape(ALLOWED_DOMAIN),email): return fail('Company email required')
    new_email=b.get('email',email)
    if not isinstance(new_email,str): return fail('Invalid email')
    new_email=new_email.strip().lower()
    if not re.fullmatch(r'[a-z0-9._+-]+@'+re.escape(ALLOWED_DOMAIN),new_email): return fail('Company email required')
    if new_email!=email and (request.method=='POST' or email==actor['email'] or email==BOOTSTRAP_ADMIN or new_email==BOOTSTRAP_ADMIN): return fail('This account email cannot be changed',409)
    name=b.get('name'); role=b.get('role'); home=b.get('homeStore'); initials=b.get('dmsInitials'); locations=b.get('locations'); active=b.get('active')
    if not isinstance(name,str) or not name.strip() or len(name)>120: return fail('Valid full name required')
    if role not in ROLES or home not in stores_for() or not isinstance(active,bool): return fail('Invalid role, location or status')
    if not isinstance(initials,str) or not re.fullmatch(r'[A-Za-z0-9]{1,20}',initials): return fail('Valid Salesperson ID required')
    if not isinstance(locations,list) or any(x not in stores_for() for x in locations): return fail('Invalid additional locations')
    if email==actor['email'] and (role!='System Admin' or not active): return fail('You cannot deactivate or demote your own account',409)
    data=dict(email=new_email,name=name.strip(),role=role,homeStore=home,dmsInitials=initials.upper(),locations=stores_for() if role=='System Admin' else list(dict.fromkeys([home]+locations)),active=active)
    ref=collection('users').document(email); audit=collection('employee_audit').document(); creating=request.method=='POST'
    @firestore.transactional
    def commit(tx):
        # Recheck the actor within the same transaction; self-demotion is prohibited.
        a=collection('users').document(actor['email']).get(transaction=tx)
        if not a.exists or a.to_dict().get('role')!='System Admin' or not a.to_dict().get('active'): raise PermissionError('System Admin required')
        old=ref.get(transaction=tx)
        if old.exists==creating: return False
        before=old.to_dict() if old.exists else {}
        if before.get('renamedTo'): return False
        if new_email!=email:
            target=collection('users').document(new_email)
            target_doc=target.get(transaction=tx)
            if target_doc.exists:
                reserved=target_doc.to_dict()
                if (new_email not in before.get('previousEmails',[]) or reserved.get('active') is not False or not reserved.get('renamedTo') or reserved['renamedTo'] not in [email]+before.get('previousEmails',[])): return False
            data['previousEmails']=[x for x in dict.fromkeys(before.get('previousEmails',[])+[email]) if x!=new_email]
            restored={**before,**data}
            restored.pop('renamedTo',None)
            tx.set(target,restored)
            tx.update(ref,{'active':False,'renamedTo':new_email})
        else:
            tx.set(ref,data,merge=True)
        tx.set(audit,dict(actor=actor['email'],employee=email,before={k:before.get(k) for k in data},after=data,at=firestore.SERVER_TIMESTAMP))
        return True
    if not commit(client.transaction()): return fail('Employee already exists' if creating else 'Employee not found or target email already reserved',409)
    return jsonify(employee=data)

@app.get('/api/employee-audit')
def employee_audit():
    employee_admin()
    rows=[]
    for doc in collection('employee_audit').order_by('at',direction=firestore.Query.DESCENDING).limit(100).stream():
        d=doc.to_dict(); d['at']=d['at'].isoformat() if d.get('at') else ''; rows.append(d)
    return jsonify(entries=rows)

@app.post('/api/records')
def create():
    u=user()
    body=request.get_json(silent=True) or {}
    if body.get('mode') not in ('draft','blank'):return fail('Invalid mode')
    if not isinstance(body.get('form'),int) or body['form']<0:return fail('Invalid form')
    # Client-generated key identifies one logical creation, even across retries.
    request_id=str(body.get('requestId','')).strip()
    if not re.fullmatch(r'[a-zA-Z0-9_-]{12,100}',request_id):
        return fail('Missing or invalid request ID')
    # Bind request keys to the authenticated employee; avoid cross-user collisions.
    import hashlib
    key=hashlib.sha256((u['email']+'|'+request_id).encode()).hexdigest()
    locations=stores_for() if u['role']=='System Admin' else u.get('locations',[])
    store=body.get('store',u.get('homeStore',''))
    if store not in stores_for() or store not in locations:
        raise PermissionError('Store is not assigned to user')
    initials=str(u.get('dmsInitials','')).strip()[:20]
    @firestore.transactional
    def create_once(tx):
        idem_ref=collection('creation_requests').document(key)
        previous=idem_ref.get(transaction=tx)
        if previous.exists:
            meta=previous.to_dict()
            if meta.get('mode')!=body['mode'] or meta.get('form')!=body['form']:
                raise ValueError('Request ID was reused for a different appraisal')
            existing_ref=collection('records').document(meta['recordId'])
            existing=existing_ref.get(transaction=tx)
            if not existing.exists:
                raise ValueError('Previously created appraisal is unavailable')
            record=existing.to_dict()
            if not visible(u,record):raise PermissionError('Store not permitted')
            if meta.get('store',record.get('store'))!=store:raise ValueError('Request ID was reused for a different location')
            return record,False
        cfg=catalog(tx=tx)
        if body['form']>=len(cfg['forms']):raise ValueError('Invalid form')
        counter=collection('counters').document('appraisals')
        snap=counter.get(transaction=tx)
        seq=((snap.to_dict() or {}).get('seq',0)+1) if snap.exists else 1
        now=datetime.datetime.now(datetime.timezone.utc).isoformat()
        record_id=f'{datetime.datetime.now().year%100:02d}-{seq:05d}'
        status='Blank Printed' if body['mode']=='blank' else 'Draft'
        r={'id':record_id,'status':status,'form':body['form'],'formName':str(body.get('formName',''))[:250], 'version':1,'salesEmail':u['email'],'salesName':u.get('name',u['email']),'initials':initials,'store':store,'created':now,'updated':now,'serial':'','make':'','model':'','customer':'','stock':'','data':{'salesinitials':initials,'location':store},'revisions':0,'audit':[{'at':now,'by':u['email'],'action':'BLANK_PRINTED' if body['mode']=='blank' else 'CREATED'}]}
        r.update(builtInFields=cfg.get('builtInFields'),sharedFields=cfg.get('sharedFields',[]),formSnapshot=cfg['forms'][body['form']],sharedLabels=cfg.get('labels',{}),formCatalogRevision=cfg['revision'],formName=cfg['forms'][body['form']]['title'])
        tx.set(counter,{'seq':seq})
        tx.create(collection('records').document(record_id),r)
        tx.create(idem_ref,{'recordId':record_id,'mode':body['mode'],'form':body['form'],'store':store,'created':now,'email':u['email']})
        return r,True
    try:
        record,created=create_once(client.transaction())
    except ValueError as e:
        return fail(str(e))
    return jsonify(record=record,created=created),(201 if created else 200)

@app.put('/api/records/<record_id>')
def update(record_id):
    u=user()
    if not re.fullmatch(r'\d{2}-\d{5,}',record_id):return fail('Invalid appraisal number')
    body=request.get_json(silent=True) or {}
    ref=collection('records').document(record_id)
    @firestore.transactional
    def apply(tx):
        snap=ref.get(transaction=tx)
        if not snap.exists:raise ValueError('Appraisal not found')
        old=snap.to_dict()
        if not visible(u,old) or not editable(u,old):raise PermissionError('Not allowed to edit this appraisal')
        completed=('Submitted','Finalized')
        newstatus=body.get('status',old['status'])
        transitions={'Draft':{'Draft','Finalized','Unused'},'Blank Printed':{'Blank Printed','Draft','Finalized','Unused'},'Submitted':{'Finalized'},'Finalized':{'Finalized'},'Unused':set(),'Void':set()}
        if newstatus not in transitions.get(old['status'],set()):raise ValueError('Invalid status transition')
        if newstatus=='Finalized' and old.get('builtInFields') is None and not str(body.get('serial',old.get('serial',''))).strip():raise ValueError('Serial number required')
        allowed=('status','serial','make','model','customer','stock','data','initials','store','revisions')
        updates={k:body[k] for k in allowed if k in body}
        previous_revision=int(old.get('revisions',0))
        requested_revision=updates.get('revisions',previous_revision)
        if type(requested_revision) is not int:raise ValueError('Invalid revision number')
        if old['status'] in completed:
            if body.get('action')!='submit_revision' or requested_revision!=previous_revision+1:
                raise PermissionError('Completed appraisal is locked; submit an explicit new revision')
        elif newstatus=='Finalized':
            if requested_revision!=previous_revision+1:raise ValueError('Invalid submission revision')
        elif requested_revision!=previous_revision:raise ValueError('Revision changes require submission')
        updates['revisions']=requested_revision
        if 'data' in updates and (not isinstance(updates['data'],dict) or len(str(updates['data']))>250000):raise ValueError('Invalid form data')
        store=updates.get('store',old.get('store'))
        if store not in stores_for():raise ValueError('Invalid store')
        if u['role']!='System Admin' and store not in u.get('locations',[]):raise PermissionError('Store is not assigned to user')
        if 'data' in updates or 'store' in updates:
            data=dict(updates.get('data',old.get('data') or {}))
            if 'location' in data and 'data' in updates and data['location']!=store:raise ValueError('Form location must match appraisal store')
            data['location']=store
            updates['data']=data
        if newstatus=='Finalized':
            values=updates.get('data',old.get('data',{}))
            for f in (old.get('builtInFields') or [])+old.get('sharedFields',[]):
                v=values.get(f['key'])
                if not f.get('hidden') and f['required'] and (v is None or v==[] or not str(v).strip()):raise ValueError('Required shared field: '+f['label'])
        updates['updated']=datetime.datetime.now(datetime.timezone.utc).isoformat()
        if newstatus=='Finalized':
            updates['submittedBy']=u['email']
            updates['submittedAt']=updates['updated']
        audit=old.get('audit',[])
        audit.append({'at':updates['updated'],'by':u['email'],'action':'REVISION_'+str(requested_revision)+'_SUBMITTED' if newstatus=='Finalized' else ('STATUS_'+newstatus if newstatus!=old['status'] else 'UPDATED')})
        updates['audit']=audit[-500:]
        tx.update(ref,updates)
        old.update(updates)
        return old
    try:return jsonify(record=apply(client.transaction()))
    except ValueError as e:return fail(str(e))


# TEST-only destination. Set to the ID of the EXISTING "TEST - Equipment Appraisals" folder.
DRIVE_ROOT_FOLDER_ID=os.environ.get('DRIVE_TEST_FOLDER_ID','').strip()
MAX_EXPORT_BYTES=28*1024*1024

def drive_service():
    """Use the dedicated Workspace user's OAuth refresh token from Secret Manager.

    Secret JSON is mounted as an environment variable by Cloud Run. Never log it.
    The dedicated account should have access only to the TEST folder.
    """
    if not DRIVE_ROOT_FOLDER_ID:
        raise RuntimeError('DRIVE_TEST_FOLDER_ID is not configured')
    secret=(os.environ.get('GOOGLE_OAUTH_SECRET_JSON') or os.environ.get('DRIVE_OAUTH_CREDENTIALS_JSON') or '').strip()
    if not secret:
        raise RuntimeError('GOOGLE_OAUTH_SECRET_JSON secret is not configured')
    try:
        config=json.loads(secret)
        required=('client_id','client_secret','refresh_token')
        if not all(config.get(k) for k in required):
            raise ValueError('OAuth credentials are missing required fields')
        credentials=OAuthCredentials(
            token=None,
            refresh_token=config['refresh_token'],
            token_uri='https://oauth2.googleapis.com/token',
            client_id=config['client_id'],
            client_secret=config['client_secret'],
            scopes=['https://www.googleapis.com/auth/drive'],
        )
        credentials.refresh(Request())
    except Exception as exc:
        raise RuntimeError('Google Drive OAuth credentials could not be refreshed') from exc
    return build('drive','v3',credentials=credentials,cache_discovery=False)

def drive_child(service,parent,name):
    escaped=name.replace("'", "\\'")
    result=service.files().list(q=f"'{parent}' in parents and name = '{escaped}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",fields='files(id,name),nextPageToken',pageSize=100,supportsAllDrives=True,includeItemsFromAllDrives=True).execute()
    if result.get('files'): return result['files'][0]['id']
    obj=service.files().create(body={'name':name,'mimeType':'application/vnd.google-apps.folder','parents':[parent]},fields='id',supportsAllDrives=True).execute()
    return obj['id']

def drive_upload(service,parent,name,data,mime):
    # A retry replaces only the same revision's file, avoiding duplicate exports.
    escaped=name.replace("'", "\\'")
    found=service.files().list(q=f"'{parent}' in parents and name = '{escaped}' and trashed = false",fields='files(id,name)',pageSize=100,supportsAllDrives=True,includeItemsFromAllDrives=True).execute().get('files',[])
    media=MediaIoBaseUpload(io.BytesIO(data),mimetype=mime,resumable=False)
    if found:
        return service.files().update(fileId=found[0]['id'],media_body=media,fields='id,webViewLink',supportsAllDrives=True).execute()
    return service.files().create(body={'name':name,'parents':[parent]},media_body=media,fields='id,webViewLink',supportsAllDrives=True).execute()

@app.post('/api/records/<record_id>/drive-export')
def export_submitted(record_id):
    u=user()
    if not re.fullmatch(r'\d{2}-\d{5,}',record_id):return fail('Invalid appraisal number')
    snap=collection('records').document(record_id).get()
    if not snap.exists:return fail('Appraisal not found',404)
    r=snap.to_dict()
    if not visible(u,r):raise PermissionError('Not allowed to view this appraisal')
    if not editable(u,r):raise PermissionError('Not allowed to export this appraisal')
    if r.get('status') not in ('Submitted','Finalized'):return fail('Only submitted appraisals can be exported')
    if not DRIVE_ROOT_FOLDER_ID:return fail('TEST Google Drive destination has not been configured',503)
    try:
        revision=int(request.form.get('revision','-1'))
        if revision!=int(r.get('revisions',0)):return fail('Appraisal revision changed; reopen and retry export',409)
        clean=request.files.get('appraisal_only')
        combined=request.files.get('complete_appraisal')
        if not clean or not combined:return fail('Both appraisal PDFs are required')
        clean_bytes=clean.read(); combined_bytes=combined.read()
        if not clean_bytes.startswith(b'%PDF-') or not combined_bytes.startswith(b'%PDF-'):return fail('Invalid PDF file')
        entries=[]
        for f in request.files.getlist('photos'):
            raw=f.read();mime=f.mimetype or ''
            if not mime.startswith('image/') or not raw:return fail('Invalid equipment photo')
            entries.append((f,raw,mime))
        for f in request.files.getlist('internal_photos'):
            raw=f.read();mime=f.mimetype or ''
            if not mime.startswith('image/') or not raw:return fail('Invalid internal photo')
            entries.append((f,raw,mime))
        for f in request.files.getlist('supporting_documents'):
            raw=f.read();mime=f.mimetype or ''
            if not (mime.startswith('image/') or mime=='application/pdf') or not raw:return fail('Invalid supporting document')
            entries.append((f,raw,mime))
        total=len(clean_bytes)+len(combined_bytes)+sum(len(raw) for _,raw,_ in entries)
        if total>MAX_EXPORT_BYTES:return fail('Export exceeds 28 MB. Reduce photo sizes and retry.',413)
        if len(entries)>70:return fail('Too many attachments')
        # TEST folder layout: Store / Salesperson - Initials / ID - Make Model.
        # Latest export lives at the appraisal root; older submissions are archived.
        service=drive_service()
        store=r.get('store')
        if store not in stores_for():return fail('Invalid appraisal store')
        def safe_name(value, fallback, limit=90):
            value=re.sub(r'[\\/<>:"|?*\x00-\x1f]+',' ',str(value or '')).strip(' .')
            return (value[:limit].strip(' .') or fallback)
        salesperson=safe_name(r.get('salesName') or r.get('salesEmail'),'Unknown Salesperson')
        initials=safe_name(r.get('initials') or (r.get('data') or {}).get('salesinitials'),'No Initials',20)
        equipment=' '.join(x for x in (safe_name(r.get('make'),'',45),safe_name(r.get('model'),'',45)) if x).strip()
        appraisal_name=record_id+(' - '+equipment if equipment else '')
        store_folder=drive_child(service,DRIVE_ROOT_FOLDER_ID,store)
        sales_folder=drive_child(service,store_folder,salesperson+' - '+initials)
        parent=drive_child(service,sales_folder,appraisal_name)

        def list_children(folder):
            found=[];page=None
            while True:
                args=dict(q=f"'{folder}' in parents and trashed = false",fields='nextPageToken,files(id,name,mimeType)',pageSize=100,supportsAllDrives=True,includeItemsFromAllDrives=True)
                if page:args['pageToken']=page
                result=service.files().list(**args).execute()
                found.extend(result.get('files',[]));page=result.get('nextPageToken')
                if not page:break
            return found

        def move_item(item_id,src,dst):
            service.files().update(fileId=item_id,addParents=dst,removeParents=src,fields='id,parents',supportsAllDrives=True).execute()

        # A staging folder prevents incomplete uploads from replacing a usable appraisal.
        # Retrying an export reuses this staging folder and never creates a new version.
        stage=drive_child(service,parent,'_Export In Progress')
        drive_upload(service,stage,f'{record_id} - Appraisal Only.pdf',clean_bytes,'application/pdf')
        drive_upload(service,stage,f'{record_id} - Complete Appraisal.pdf',combined_bytes,'application/pdf')
        photos_folder=drive_child(service,stage,'Equipment Photos')
        internal_folder=None
        support_folder=None
        for category in ('photos','internal_photos','supporting_documents'):
            for i,f in enumerate(request.files.getlist(category),1):
                extension=os.path.splitext(f.filename or '')[1].lower()
                if extension not in ('.jpg','.jpeg','.png','.webp','.heic','.pdf'):
                    extension='.pdf' if f.mimetype=='application/pdf' else '.jpg'
                if category=='photos':dest=photos_folder
                elif category=='internal_photos':
                    if internal_folder is None:internal_folder=drive_child(service,stage,'Internal Photos & Documents')
                    dest=internal_folder
                else:
                    if support_folder is None:support_folder=drive_child(service,stage,'Internal Photos & Documents')
                    dest=support_folder
                f.stream.seek(0)
                drive_upload(service,dest,f'{category}-{i:02d}{extension}',f.read(),f.mimetype or 'application/octet-stream')

        export_info=r.get('driveExport') or {}
        previous_revision=int(export_info.get('revision',0) or 0)
        # Archive only when a NEW revision is being exported; a retry is not a resubmission.
        previous_items=[item for item in list_children(parent) if item['name'] not in ('_Export In Progress','Archived Versions')]
        if previous_items and revision>previous_revision:
            archive=drive_child(service,parent,'Archived Versions')
            old_version=drive_child(service,archive,'Version '+str(previous_revision or max(1,revision-1)))
            for item in previous_items:move_item(item['id'],parent,old_version)
        elif previous_items and revision==previous_revision:
            # Retry: replace the files for this same version, without creating history.
            # Preserve an existing file until the new staging upload has completed.
            for item in previous_items:
                service.files().delete(fileId=item['id'],supportsAllDrives=True).execute()
        elif previous_items:
            return fail('A newer export already exists. Reopen the appraisal before exporting.',409)
        for item in list_children(stage):move_item(item['id'],stage,parent)
        service.files().delete(fileId=stage,supportsAllDrives=True).execute()
        link='https://drive.google.com/drive/folders/'+parent
        collection('records').document(record_id).update({'driveExport':{'revision':revision,'folderId':parent,'url':link,'exportedAt':datetime.datetime.now(datetime.timezone.utc).isoformat(),'exportedBy':u['email']}})
        try:
            notification=notify_export(r,revision,link,combined_bytes)
        except Exception:
            app.logger.exception('Notification processing failed')
            notification={'status':'uncertain','message':'Check notification history before retrying'}
        return jsonify(ok=True,folderUrl=link,revision=revision,notification=notification)
    except Exception:
        app.logger.exception('Google Drive export failed for %s',record_id)
        return fail('Google Drive export failed. Appraisal remains submitted in Firestore. Retry export from the appraisal page.',502)



# Help-only AI pilot. Authentication is required; no appraisal record data is sent.
@app.post('/api/support/tickets')
def submit_support_ticket():
    """Append to existing IT ticket sheet; requires Sheets API and service-account sheet access."""
    try:
        u=user()
    except PermissionError as exc:
        return fail(str(exc),401)
    payload=request.get_json(silent=True) or {}
    title=str(payload.get('title','')).strip()
    details=str(payload.get('details','')).strip()
    if not title or not details or len(title)>150 or len(details)>3000:
        return fail('Issue title and details are required (150 / 3000 character limits).')
    spreadsheet_id=os.environ.get('IT_TICKET_SPREADSHEET_ID','').strip()
    sheet_tab=os.environ.get('IT_TICKET_SHEET_TAB','').strip()
    if not spreadsheet_id or not sheet_tab:
        return fail('Ticket submission is not configured yet. Please contact IT.',503)
    request_id=str(payload.get('requestId',''))
    if not re.fullmatch(r'[a-zA-Z0-9_-]{12,100}',request_id):return fail('Invalid ticket request ID')
    recipient=os.getenv('APPRAISAL_TEST_EMAIL','').strip()
    if not re.fullmatch(r'[a-zA-Z0-9._%+-]+@'+re.escape(ALLOWED_DOMAIN),recipient):return fail('TEST recipient not configured',503)
    ref=collection('support_ticket_requests').document(hashlib.sha256((u['email']+'|'+request_id).encode()).hexdigest())
    @firestore.transactional
    def claim(tx):
        old=ref.get(transaction=tx).to_dict()
        if old and old.get('status')!='rejected':return old,False
        info={'status':'writing','email':u['email'],'at':datetime.datetime.now(datetime.timezone.utc).isoformat()}
        tx.set(ref,info);return info,True
    info,claimed=claim(client.transaction())
    if not claimed:
        if info.get('status')=='saved':return jsonify(ok=True,emailStatus=info.get('emailStatus','unknown'),duplicate=True)
        return fail('Ticket outcome pending or unknown. Contact IT before submitting again.',409)
    title='[TEST] '+title
    details += '\n\nSource: Appraisals 1.0.0 TEST\nStore: '+str(u.get('homeStore') or ', '.join(u.get('locations',[])))+'\nTicket reference: '+request_id
    now=datetime.datetime.now(datetime.timezone.utc).isoformat()
    row=[now,u.get('name',u['email']),u['email'],title,details,u['email'],'','New','']
    try:
        import google.auth
        credentials,_=google.auth.default(scopes=['https://www.googleapis.com/auth/spreadsheets'])
        sheets=build('sheets','v4',credentials=credentials,cache_discovery=False)
        escaped=sheet_tab.replace("'","''")
        result=sheets.spreadsheets().values().append(spreadsheetId=spreadsheet_id,
            range=f"'{escaped}'!B:J",valueInputOption='RAW',insertDataOption='INSERT_ROWS',
            body={'values':[row]}).execute(num_retries=0)
    except HttpError as exc:
        code=int(exc.resp.status)
        app.logger.exception('IT ticket append failed (HTTP %s)',code)
        if code in (400,401,403,404,429):
            ref.set(dict(info,status='rejected',errorCode=code))
            return jsonify(error='Google Sheets rejected the ticket (HTTP '+str(code)+'). Contact IT to correct the issue, then retry this ticket.',retryable=True),502
        return fail('Ticket save outcome unknown. Contact IT before submitting again.',502)
    except Exception:
        app.logger.exception('IT ticket append failed')
        return fail('Ticket save outcome unknown. Contact IT before submitting again.',502)
    info.update(status='saved',emailStatus='pending',updatedRange=result.get('updates',{}).get('updatedRange',''))
    ref.set(info)
    try:
        import requests
        sender=os.getenv('SENDGRID_FROM_EMAIL','').strip(); key=os.getenv('SENDGRID_API_KEY','')
        if not sender or not key:raise ValueError('Missing email configuration')
        mail={'personalizations':[{'to':[{'email':recipient}]}],'from':{'email':sender,'name':os.getenv('SENDGRID_FROM_NAME',"Arnold's Appraisals")},'subject':title.replace('\r',' ').replace('\n',' '),'content':[{'type':'text/plain','value':'New IT support ticket (TEST)\n\nEmployee: '+str(u.get('name',u['email']))+'\nEmail: '+u['email']+'\nIssue: '+title+'\n\n'+details}]}
        response=requests.post('https://api.sendgrid.com/v3/mail/send',headers={'Authorization':'Bearer '+key},json=mail,timeout=25)
        info['emailStatus']='accepted' if response.status_code==202 else ('unknown' if response.status_code>=500 else 'failed')
    except Exception:
        app.logger.exception('IT ticket email failed');info['emailStatus']='unknown'
    ref.set(info)
    return jsonify(ok=True,emailStatus=info['emailStatus'],updatedRange=info['updatedRange'])

@app.post('/api/support/ask')
def support_ask():
    user()
    return fail('AI support is disabled for launch.',503)
    try:
        u=user()
    except PermissionError:
        return fail('Sign in to use the support assistant.',401)
    payload=request.get_json(silent=True) or {}
    question=str(payload.get('question','')).strip()
    if not question or len(question)>1000:
        return fail('Enter a question up to 1000 characters.')
    api_key=os.environ.get('OPENAI_API_KEY','')
    if not api_key:
        return jsonify(answer='The AI assistant has not been configured yet. Please use the How-To tab or Report Issue to contact IT.',configured=False)
    import requests
    knowledge=(
        'You are a read-only help assistant for Arnold Companies Equipment Appraisal TEST system. '
        'Answer only how-to questions about the appraisal workflow. Never request passwords or sensitive customer information. '
        'If unsure, say so and direct the user to Report Issue. Never claim to have accessed a live appraisal or changed records. '
        'Known workflow: Save Draft saves to Firestore without Drive export; Submit creates a submitted revision; '
        'Google Drive export organizes files by store, salesperson, appraisal folder; latest exports in main folder, '
        'older submitted versions in Archived Versions. Google Drive export may fail separately from successful submission. '
        'Submission finalizes the appraisal without manager approval.'
    )
    try:
        response=requests.post('https://api.openai.com/v1/responses',headers={'Authorization':'Bearer '+api_key,'Content-Type':'application/json'},json={
            'model':os.environ.get('OPENAI_SUPPORT_MODEL','gpt-4.1-mini'),
            'instructions':knowledge,
            'input':question,
            'max_output_tokens':350,
            'store':False
        },timeout=25)
        response.raise_for_status()
        data=response.json()
        parts=[c.get('text','') for item in data.get('output',[]) for c in item.get('content',[]) if c.get('type')=='output_text']
        answer='\n'.join(parts).strip()
        return jsonify(answer=answer or 'I could not generate an answer. Please report the issue to IT.',configured=True)
    except Exception:
        app.logger.exception('Support AI request failed')
        return fail('AI support is temporarily unavailable. Please use Report Issue.',502)


# TEST notification settings and per-revision send ledger.
@app.route('/api/notification-settings', methods=['GET','PUT'])
def notification_settings():
    u=user()
    if u['role']!='System Admin':raise PermissionError('System Admin required')
    ref=collection('settings').document('notifications')
    if request.method=='GET':return jsonify(stores=(ref.get().to_dict() or {}).get('stores',{}),testEmail=os.getenv('APPRAISAL_TEST_EMAIL',''),itRecipients=(ref.get().to_dict() or {}).get('itRecipients',['itadmin@arnoldsinc.com']))
    body=request.get_json(silent=True) or {}; stores=body.get('stores')
    if not isinstance(stores,dict) or set(stores)!=set(stores_for()):return fail('Invalid stores')
    for store, groups in stores.items():
        if not isinstance(groups,dict) or set(groups)!={'admin','manager'}:return fail('Invalid recipient groups')
        for addresses in groups.values():
            if not isinstance(addresses,list) or len(addresses)>20 or any(not isinstance(a,str) or not re.fullmatch(r'[a-zA-Z0-9._%+-]+@'+re.escape(ALLOWED_DOMAIN),a) for a in addresses):return fail('Use company email addresses only')
    it=body.get('itRecipients')
    if not isinstance(it,list) or not 1<=len(it)<=20 or any(not isinstance(a,str) or not re.fullmatch(r'[a-zA-Z0-9._%+-]+@'+re.escape(ALLOWED_DOMAIN),a) for a in it):return fail('Enter at least one valid company IT email address')
    ref.set({'stores':stores,'itRecipients':list(dict.fromkeys(it)),'updatedBy':u['email']},merge=True)
    return jsonify(ok=True)

def notify_export(r,revision,link,pdf):
    import base64, requests
    # Fail closed: this TEST build never sends to configured store recipients.
    recipient=os.getenv('APPRAISAL_TEST_EMAIL','').strip()
    sender=os.getenv('SENDGRID_FROM_EMAIL','').strip(); key=os.getenv('SENDGRID_API_KEY','')
    ref=collection('notification_history').document(r['id']+'_'+str(revision))
    @firestore.transactional
    def claim(tx):
        old=ref.get(transaction=tx).to_dict() or {}
        if old.get('status') in ('accepted','sending','uncertain'):return old,False
        info={'status':'sending','revision':revision,'recipient':recipient,'at':datetime.datetime.now(datetime.timezone.utc).isoformat()}
        tx.set(ref,info);return info,True
    info,claimed=claim(client.transaction())
    if not claimed:return info
    def finish(status,message):
        info.update(status=status,message=message);ref.set(info);return info
    if not recipient or not sender or not key:return finish('failed','Email configuration missing')
    if not re.fullmatch(r'[a-zA-Z0-9._%+-]+@'+re.escape(ALLOWED_DOMAIN),recipient):return finish('failed','Invalid TEST recipient')
    if len(pdf)>20*1024*1024:return finish('failed','PDF exceeds email attachment limit')
    equipment=' '.join(str(r.get(k) or '') for k in ('make','model')).strip()
    title='Revised Appraisal Submitted' if revision>1 else 'New Appraisal Submitted'
    subject='[TEST] '+title+' | #'+r['id']+' | '+equipment
    text=title+'.\n\n'+'\n'.join(label+': '+str(value or '—') for label,value in [('Appraisal Number',r['id']),('Location',r.get('store')),('Salesperson',r.get('salesName')),('Customer',r.get('customer')),('Equipment',equipment),('Submitted (UTC)',r.get('updated'))])+'\n\nThe completed appraisal is attached for your review.\nView Appraisal in Google Drive: '+link+'\n\nThis is an automated TEST notification from Arnold’s Appraisal System.'
    payload={'personalizations':[{'to':[{'email':recipient}]}],'from':{'email':sender,'name':os.getenv('SENDGRID_FROM_NAME',"Arnold's Appraisals")},'subject':subject,'content':[{'type':'text/plain','value':text}],'attachments':[{'content':base64.b64encode(pdf).decode(),'type':'application/pdf','filename':r['id']+' - Complete Appraisal.pdf','disposition':'attachment'}]}
    try:
        response=requests.post('https://api.sendgrid.com/v3/mail/send',headers={'Authorization':'Bearer '+key},json=payload,timeout=25)
    except requests.RequestException:return finish('uncertain','Send outcome unknown; check SendGrid activity before retrying')
    if response.status_code==202:return finish('accepted','Accepted by SendGrid; delivery not confirmed')
    if response.status_code>=500:return finish('uncertain','SendGrid server error; check activity before retrying')
    return finish('failed','SendGrid rejected request (HTTP '+str(response.status_code)+')')

@app.get('/api/records/<record_id>/notification')
def notification_status(record_id):
    u=user();r=collection('records').document(record_id).get().to_dict()
    if not r or not visible(u,r):return fail('Appraisal not available',404)
    return jsonify(notification=collection('notification_history').document(record_id+'_'+str(r.get('revisions',0))).get().to_dict() or {})

@app.post('/api/records/<record_id>/notification/retry')
def retry_notification(record_id):
    u=user();r=collection('records').document(record_id).get().to_dict()
    if not r or not editable(u,r):return fail('Appraisal not available',403)
    rev=int(r.get('revisions',0));export=r.get('driveExport') or {}
    if r.get('status') not in ('Submitted','Finalized') or export.get('revision')!=rev:return fail('Complete Drive export first',409)
    service=drive_service();folder=export['folderId'];name=record_id+' - Complete Appraisal.pdf'
    files=service.files().list(q=f"'{folder}' in parents and name = '{name}' and trashed = false",fields='files(id)',supportsAllDrives=True,includeItemsFromAllDrives=True).execute().get('files',[])
    if len(files)!=1:return fail('Exported PDF not uniquely available',409)
    pdf=service.files().get_media(fileId=files[0]['id'],supportsAllDrives=True).execute()
    return jsonify(notification=notify_export(r,rev,export['url'],pdf))

@app.get('/api/health')
def health():return jsonify(status='ok',environment='TEST',version='1.0.0')

if __name__=='__main__':app.run(host='0.0.0.0',port=int(os.getenv('PORT','8080')))

# Build: 02.9.5e navigation polish 20261129-r1

# Employee layout build 20261129-r3
