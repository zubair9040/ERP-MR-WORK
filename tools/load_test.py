# Load test: python3 tools/load_test.py USERS SECONDS THINK_SECONDS  (needs the ERP running on 127.0.0.1:8123 with admin / admin12345 and a demo database)
import requests, threading, time, random, re, statistics, sys, collections
BASE="http://127.0.0.1:8123"; USERS=int(sys.argv[1]); DUR=int(sys.argv[2]); THINK=float(sys.argv[3])
stats=collections.defaultdict(list); errors=collections.Counter(); lock=threading.Lock()
SLOW=[]
def rec(name,t,ok,code):
    with lock:
        stats[name].append(t)
        if t>5: SLOW.append((round(time.time()-T0),name,round(t)))
        if not ok: errors[f"{name} {code}"]+=1
def user(i):
    s=requests.Session()
    time.sleep(i*0.5)
    r=s.get(BASE+'/login'); tok=re.search(r'name="_csrf" value="([^"]+)"',r.text).group(1)
    s.post(BASE+'/login',data={'username':'admin','password':'admin12345','_csrf':tok})
    cust=[11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50]
    end=time.time()+DUR
    def get(name,url):
        t=time.time()
        try:
            r=s.get(BASE+url,timeout=120); rec(name,time.time()-t,r.status_code==200,r.status_code)
        except Exception as e: rec(name,time.time()-t,False,type(e).__name__)
    while time.time()<end:
        a=random.random()
        if a<.15: get('dashboard','/')
        elif a<.35: get('invoices list','/invoices')
        elif a<.45: get('payments list','/payments')
        elif a<.55: get('customers','/customers')
        elif a<.65: get('customer api',f'/api/customer/{random.choice(cust)}')
        elif a<.72: get('search','/invoices?q=PO-%d'%random.randint(1,3000))
        elif a<.80: get('new invoice form','/invoices/new')
        elif a<.86: get('report sales','/reports/sales?by=customer')
        elif a<.90: get('pending POs','/pending-pos')
        elif a<.94: get('item report','/hbl/item-report')
        else:
            t=time.time()
            try:
                r=s.get(BASE+'/invoices/new'); tk=re.search(r'name="_csrf" value="([^"]+)"',r.text).group(1)
                r=s.post(BASE+'/invoices/new',data={'_csrf':tk,'customer_id':random.choice([11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99, 100, 101, 102, 103, 104, 105, 106, 107, 108, 109, 110, 111, 112, 113, 114, 115, 116, 117, 118, 119, 120, 121, 122, 123, 124, 125, 126, 127, 128, 129, 130, 131, 132, 133, 134, 135, 136, 137, 138, 139, 140, 141, 142, 143, 144, 145, 146, 147, 148, 149, 150, 151, 152, 153, 154, 155, 156, 157, 158, 159, 160, 161, 162, 163, 164, 165, 166, 167, 168, 169, 170, 171, 172, 173, 174, 175, 176, 177, 178, 179, 180, 181, 182, 183, 184, 185, 186, 187, 188, 189, 190, 191, 192, 193, 194, 195, 196, 197, 198, 199, 200, 201, 202, 203, 204, 205, 206, 207, 208, 209, 210, 211, 212, 213, 214, 215, 216, 217, 218, 219, 220, 221, 222, 223, 224, 225, 226, 227, 228, 229, 230, 231, 232, 233, 234, 235, 236, 237, 238, 239, 240, 241, 242, 243, 244, 245, 246, 247, 248, 249, 250, 251, 252, 253, 254, 255, 256, 257, 258, 259, 260, 261, 262, 263, 264, 265, 266, 267, 268, 269, 270, 271, 272, 273, 274, 275, 276, 277, 278, 279, 280, 281, 282, 283, 284, 285, 286, 287, 288, 289, 290, 291, 292, 293, 294, 295, 296, 297, 298, 299, 300, 301, 302, 303, 304, 305, 306, 307, 308, 309, 310]) ,'date':'2026-12-02','code':['SE00000568'],'qty':['2'],'price':['100'],'unit':[''],'description':[''],'item_id':[''],'kind':['item'],'tax_rate':'0'},allow_redirects=False,timeout=120)
                rec('save invoice',time.time()-t,r.status_code in (302,200),r.status_code)
            except Exception as e: rec('save invoice',time.time()-t,False,type(e).__name__)
        time.sleep(random.uniform(THINK*0.4,THINK*1.6))
ths=[threading.Thread(target=user,args=(i,)) for i in range(USERS)]
T0=time.time(); t0=time.time(); [t.start() for t in ths]; [t.join() for t in ths]
print('slow (at second, name, secs):',sorted(SLOW)[:40])
tot=sum(len(v) for v in stats.values())
print(f"{USERS} users, {DUR}s, {tot} requests, {tot/(time.time()-t0):.1f} req/s, errors: {dict(errors) or 'none'}")
for k,v in sorted(stats.items()):
    v.sort(); print(f"{k:18s} n={len(v):4d}  median {statistics.median(v)*1000:6.0f} ms   p95 {v[int(len(v)*.95)-1]*1000:6.0f} ms   max {v[-1]*1000:6.0f} ms")
