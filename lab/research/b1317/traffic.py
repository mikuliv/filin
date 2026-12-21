"""Только внутренний сервис. Никаких внешних переходов и прокси."""
import sys,json,time,random,http.client,http.server,urllib.request,urllib.error,socket
PROFILES=["/ /docs /img /style","/img /css /js","/docs /docs /","/api/items /api/page","/api/pulse","/status","/health","/cron /status","/file /chunk","/version /update","/login /profile /logout","/session /logout","/old /docs","/missing / /status","/api/items /img /","/api/pulse /health","/version","/docs /css","/login /logout","/file /status","/sync /api/items","/status /metrics","/health /metrics /api/pulse","/old /missing /docs","/ /login /file /logout"]
class Target(http.server.BaseHTTPRequestHandler):
 def do_GET(self):
  body=b"x"*(8192 if self.path in ["/file","/update"] else 100+len(self.path)*23)
  self.send_response(404 if self.path in ["/missing","/old"] else 200)
  self.send_header("Content-Length",str(len(body)))
  self.end_headers()
  self.wfile.write(body)
 def log_message(self,*args):pass

def client(i):
 rng=random.Random(i+1317)
 env=i%6
 host=socket.gethostbyname("server")
 opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
 windows=[]
 for j in range(20):
  profile=(i*7+j)%25
  paths=PROFILES[profile].split()
  lib=(i+j)%2
  records=[]
  for k in range(rng.randint(4,8)):
   path=paths[k%len(paths)]
   port=8080+int(env>=3 and k%2)
   if lib:
    try:r=opener.open(f"http://{host}:{port}{path}",timeout=3)
    except urllib.error.HTTPError as ex:r=ex
    src=r.fp.raw._sock.getsockname()[1] if r.status==200 else r.fp.fp.raw._sock.getsockname()[1]
   else:
    c=http.client.HTTPConnection(host,port,timeout=3)
    c.connect()
    src=c.sock.getsockname()[1]
    c.request("GET",path)
    r=c.getresponse()
   records.append([src,port,path,r.status,len(r.read())])
   r.close()
   time.sleep([.004,.012,.026][env%3]*rng.uniform(.7,1.3))
  windows.append(dict(profile=profile,client=lib,records=records))
 print(json.dumps(dict(host=host,env=env,windows=windows)))

if __name__=="__main__":
 if len(sys.argv)>1:client(int(sys.argv[1]))
 else:
  import threading
  other=http.server.HTTPServer(("",8081),Target)
  threading.Thread(target=other.serve_forever,daemon=True).start()
  http.server.HTTPServer(("",8080),Target).serve_forever()
