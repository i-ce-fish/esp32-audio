from alembic import op

revision = "v1"
down_revision = None
DDL = """CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY, credential TEXT UNIQUE, role TEXT,name TEXT,version TEXT,persona TEXT,model TEXT,voice TEXT,memory TEXT,volume INTEGER,wake INTEGER,rate REAL);
 CREATE TABLE IF NOT EXISTS pairs(id INTEGER PRIMARY KEY,a TEXT,b TEXT,created INTEGER,ended INTEGER);
 CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY,pair INTEGER,caller TEXT,callee TEXT,started INTEGER,ended INTEGER);
 CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,pair INTEGER,sender TEXT,recipient TEXT,due INTEGER,state TEXT,audio BLOB);
 CREATE TABLE IF NOT EXISTS stories(id INTEGER PRIMARY KEY,device TEXT,created INTEGER,topic TEXT,elapsed INTEGER,budget INTEGER);
 CREATE TABLE IF NOT EXISTS parts(id INTEGER PRIMARY KEY,story INTEGER,text TEXT,offset INTEGER,audio BLOB);
 CREATE TABLE IF NOT EXISTS turns(id INTEGER PRIMARY KEY,device TEXT,question TEXT,answer TEXT);
 CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY,device TEXT,at INTEGER,event TEXT);"""


def upgrade():
    for q in DDL.split(";"):
        if q.strip():
            op.execute(q)
