"""Noche de juegos: guarda lo que la familia manda desde su celular hasta que el juego lo recoge.

Los celulares entran con la clave de la sala, que va en el link. Solo ven nombres
y caras. Las anécdotas y fotos viejas solo se leen con la llave de la tele.
"""
import base64, hashlib, hmac, json, os, re, secrets, threading, time, traceback, unicodedata
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

BD = os.environ.get("DATABASE_URL", "")
SALA_HASH = os.environ["SALA_HASH"]
LLAVE_HASH = os.environ["LLAVE_HASH"]
FOTO = re.compile(r"data:image/jpeg;base64,[A-Za-z0-9+/]+={0,2}\Z")
ID = re.compile(r"[a-z0-9]{10,24}\Z")
MAX_GENTE, MAX_ENVIOS, MAX_CUERPO, MAX_TOTAL = 60, 40, 3_000_000, 600_000_000

TABLAS = """
CREATE TABLE IF NOT EXISTS contador (k TEXT PRIMARY KEY, v BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS persona (pid TEXT PRIMARY KEY, nombre TEXT NOT NULL, igual TEXT NOT NULL UNIQUE, foto TEXT NOT NULL, v TEXT NOT NULL, tono INTEGER NOT NULL, n BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS aparato (id TEXT PRIMARY KEY, pid TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS envio (k TEXT PRIMARY KEY, id TEXT NOT NULL, pid TEXT NOT NULL, tipo TEXT NOT NULL, t TEXT NOT NULL, a TEXT NOT NULL, a_pid TEXT NOT NULL, foto TEXT NOT NULL, quien TEXT NOT NULL, anio TEXT NOT NULL, n BIGINT NOT NULL);
INSERT INTO contador (k, v) VALUES ('n', 0) ON CONFLICT (k) DO NOTHING;
INSERT INTO contador (k, v) VALUES ('peso', 0) ON CONFLICT (k) DO NOTHING;
"""


class Base:
    """Una sola conexión compartida. En pruebas usa SQLite."""

    def __init__(self):
        self.turno, self.con = threading.RLock(), None
        self.local = BD.startswith("sqlite:")

    def abre(self):
        if self.local:
            import sqlite3
            self.con = sqlite3.connect(BD[7:], check_same_thread=False)
        else:
            import psycopg
            self.con = psycopg.connect(BD, connect_timeout=10)
        for orden in filter(str.strip, TABLAS.split(";")):
            self.con.execute(orden)
        self.con.commit()

    @contextmanager
    def usa(self):
        with self.turno:
            if self.con is not None and not self.local:
                try:
                    self.con.execute("SELECT 1")
                except Exception:  # la base cortó la conexión mientras nadie entraba
                    self.con = None
            if self.con is None:
                self.abre()
            try:
                yield self
                self.con.commit()
            except BaseException:
                try:
                    self.con.rollback()
                except Exception:
                    self.con = None
                raise

    def __call__(self, orden, *datos):
        cur = self.con.execute(orden.replace("%s", "?") if self.local else orden, datos)
        return cur.fetchall() if cur.description else []

    def siguiente(self):
        return self("UPDATE contador SET v = v + 1 WHERE k = 'n' RETURNING v")[0][0]


bd = Base()
novedad = threading.Condition()


def avisa():
    with novedad:
        novedad.notify_all()


def texto(v, largo):
    v = re.sub(r"[\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]+", " ", v) if isinstance(v, str) else ""
    return re.sub(r"\s+", " ", v).strip()[:largo].strip()


def foto(v, tope):
    return v if isinstance(v, str) and len(v) <= tope and FOTO.match(v) else ""


def llano(nombre):
    """'  Sofía ' y 'sofia' son la misma persona."""
    return "".join(c for c in unicodedata.normalize("NFD", nombre) if not unicodedata.combining(c)).casefold().strip()


def coincide(valor, huella):
    return hmac.compare_digest(hashlib.sha256(valor.encode()).hexdigest(), huella)


class No(Exception):
    def __init__(self, estado, clave):
        self.estado, self.clave = estado, clave


class Puerta(BaseHTTPRequestHandler):
    server_version, sys_version, timeout, protocol_version = "NocheDeJuegos", "", 60, "HTTP/1.1"

    def log_message(self, *a):
        pass

    def manda(self, cuerpo, tipo="application/json; charset=utf-8", estado=200, guarda=False):
        if not isinstance(cuerpo, bytes):
            cuerpo = json.dumps(cuerpo, ensure_ascii=False).encode()
        self.send_response(estado)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "private, max-age=604800, immutable" if guarda else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Robots-Tag", "noindex")
        # sin cookies ni sesiones: la clave viaja en cada petición
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "content-type, authorization")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(cuerpo)

    def cuerpo(self):
        try:
            largo = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            largo = 0
        if not 0 < largo <= MAX_CUERPO:
            self.close_connection = True
            raise No(413 if largo > MAX_CUERPO else 400, "datos")
        try:
            dato = json.loads(self.rfile.read(largo))
        except ValueError:
            raise No(400, "datos")
        if not isinstance(dato, dict):
            raise No(400, "datos")
        return dato

    def atiende(self, hace):
        try:
            hace()
        except No as e:
            self.manda({"error": e.clave}, estado=e.estado)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception:
            traceback.print_exc()  # sin los datos de la familia
            self.manda({"error": "red"}, estado=500)

    def do_OPTIONS(self):
        self.manda(b"", estado=200)

    def do_GET(self):
        self.atiende(self.lee)

    def do_HEAD(self):
        self.atiende(self.lee)

    def do_POST(self):
        self.atiende(self.recibe)

    def partes(self):
        u = urlsplit(self.path)
        self.q = {k: v[0] for k, v in parse_qs(u.query).items()}
        return [x for x in u.path.split("/") if x]

    def es_la_tele(self):
        llave = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        if not coincide(llave, LLAVE_HASH):
            time.sleep(0.5)
            raise No(403, "llave")

    def es_la_sala(self, codigo):
        if not coincide(codigo.upper(), SALA_HASH):
            time.sleep(0.5)
            raise No(404, "codigo")

    def lee(self):
        p = self.partes()
        if not p or p == ["salud"]:
            return self.manda({"ok": True})
        if p[0] == "tele":
            self.es_la_tele()
            if p[1:] == ["novedades"]:
                return self.novedades()
            raise No(404, "nada")
        self.es_la_sala(p[0])
        if p[1:] == ["yo"]:
            return self.yo(self.q.get("id", ""))
        if len(p) == 3 and p[1] == "cara":
            with bd.usa():
                f = bd("SELECT foto FROM persona WHERE v = %s AND v <> ''", p[2])
            if not f:
                raise No(404, "foto")
            return self.manda(base64.b64decode(f[0][0].split(",", 1)[1]), "image/jpeg", guarda=True)
        raise No(404, "nada")

    def recibe(self):
        p = self.partes()
        d = self.cuerpo()
        if p == ["tele", "borrar"]:
            self.es_la_tele()
            with bd.usa():
                for tabla in ("envio", "aparato", "persona"):
                    bd("DELETE FROM " + tabla)
                bd("UPDATE contador SET v = 0 WHERE k = 'peso'")
            return self.manda({"ok": True})
        if len(p) != 2:
            raise No(404, "nada")
        self.es_la_sala(p[0])
        if not (isinstance(d.get("id"), str) and ID.match(d["id"])):
            raise No(400, "datos")
        hace = {"entrar": self.entrar, "anecdota": self.anecdota, "foto": self.recuerdo, "quitar": self.quitar}.get(p[1])
        if not hace:
            raise No(404, "nada")
        hace(d)

    # --- la tele ---
    def novedades(self):
        try:
            desde = int(self.q.get("desde", "0"))
        except ValueError:
            desde = 0
        fin = time.time() + 20
        while True:
            eventos = self.busca(desde)
            falta = fin - time.time()
            if eventos or falta <= 0:
                return self.manda({"eventos": eventos})
            with novedad:
                novedad.wait(min(falta, 5))

    def busca(self, desde):
        with bd.usa():
            gente = [{"n": n, "tipo": "persona", "id": pid, "nombre": nombre, "foto": f}
                     for pid, nombre, f, n in bd("SELECT pid, nombre, foto, n FROM persona WHERE n > %s ORDER BY n LIMIT 12", desde)]
            cosas = [{"n": n, "tipo": tipo, "k": k, "t": t, "a": a, "foto": f, "quien": quien, "anio": anio, "de": de or ""}
                     for k, tipo, t, a, f, quien, anio, n, de in bd(
                         "SELECT e.k, e.tipo, e.t, COALESCE(s.nombre, e.a), e.foto, e.quien, e.anio, e.n, p.nombre FROM envio e "
                         "LEFT JOIN persona p ON p.pid = e.pid LEFT JOIN persona s ON s.pid = e.a_pid AND e.a_pid <> '' "
                         "WHERE e.n > %s ORDER BY e.n LIMIT 12", desde)]
        return sorted(gente + cosas, key=lambda e: e["n"])[:12]

    # --- los celulares ---
    def quien_es(self, aparato):
        r = bd("SELECT p.pid, p.nombre FROM aparato a JOIN persona p ON p.pid = a.pid WHERE a.id = %s", aparato)
        return r[0] if r else ("", "")

    def yo(self, aparato):
        with bd.usa():
            pid, nombre = self.quien_es(aparato)
            gente = [{"n": n, "f": v, "t": t} for n, v, t in bd("SELECT nombre, v, tono FROM persona ORDER BY igual")]
            mias = [{"k": k, "tipo": tipo, "t": t, "a": a, "quien": quien, "anio": anio} for k, tipo, t, a, quien, anio in bd(
                "SELECT e.k, e.tipo, e.t, COALESCE(s.nombre, e.a), e.quien, e.anio FROM envio e LEFT JOIN persona s ON s.pid = e.a_pid AND e.a_pid <> '' "
                "WHERE e.id = %s AND e.tipo <> 'quitar' ORDER BY e.n DESC", aparato)] if pid else []
        self.manda({"nombre": nombre, "gente": gente, "mias": len(mias), "lista": mias})

    def entrar(self, d):
        nombre, cara = texto(d.get("nombre"), 24).replace(",", " ").strip(), foto(d.get("foto"), 900_000)
        if not nombre or not llano(nombre):
            raise No(400, "nombre")
        with bd.usa():
            pid, _ = self.quien_es(d["id"])
            igual = bd("SELECT pid, nombre FROM persona WHERE igual = %s", llano(nombre))
            if igual and igual[0][0] != pid:
                if not d.get("soyyo"):
                    raise No(409, "ocupado")
                pid, nombre = igual[0]  # la misma persona, desde otro celular
            if not pid:
                cuantos = bd("SELECT COUNT(*) FROM persona")[0][0]
                if cuantos >= MAX_GENTE:
                    raise No(403, "lleno")
                pid = secrets.token_hex(8)
                bd("INSERT INTO persona (pid, nombre, igual, foto, v, tono, n) VALUES (%s, %s, %s, '', '', %s, %s)", pid, nombre, llano(nombre), cuantos % 6, bd.siguiente())
            else:
                bd("UPDATE persona SET nombre = %s, igual = %s, n = %s WHERE pid = %s", nombre, llano(nombre), bd.siguiente(), pid)
            if cara:
                bd("UPDATE persona SET foto = %s, v = %s WHERE pid = %s", cara, secrets.token_hex(8), pid)
            bd("INSERT INTO aparato (id, pid) VALUES (%s, %s) ON CONFLICT (id) DO UPDATE SET pid = excluded.pid", d["id"], pid)
        avisa()
        self.manda({"nombre": nombre})

    def envio(self, d, tipo, t="", a="", f="", quien="", anio=""):
        """Un envío por clave: si el celular reintenta, no se duplica."""
        k = d.get("k")
        if not (isinstance(k, str) and ID.match(k)):
            raise No(400, "datos")
        with bd.usa():
            pid, _ = self.quien_es(d["id"])
            if not pid:
                raise No(401, "entrar")
            if not bd("SELECT 1 FROM envio WHERE k = %s", k):
                if bd("SELECT COUNT(*) FROM envio WHERE id = %s", d["id"])[0][0] >= MAX_ENVIOS:
                    raise No(403, "lleno")
                if f and bd("UPDATE contador SET v = v + %s WHERE k = 'peso' RETURNING v", len(f))[0][0] > MAX_TOTAL:
                    raise No(403, "lleno")
                sobre = bd("SELECT pid FROM persona WHERE igual = %s", llano(a)) if a else []
                bd("INSERT INTO envio (k, id, pid, tipo, t, a, a_pid, foto, quien, anio, n) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                   k, d["id"], pid, tipo, t, a, sobre[0][0] if sobre else "", f, quien, anio, bd.siguiente())
            mias = bd("SELECT COUNT(*) FROM envio WHERE id = %s AND tipo <> 'quitar'", d["id"])[0][0]
        avisa()
        self.manda({"ok": True, "mias": mias})

    def anecdota(self, d):
        t, a = texto(d.get("t"), 400), texto(d.get("a"), 30)
        if not t or not a:
            raise No(400, "datos")
        self.envio(d, "anecdota", t=t, a=a)

    def recuerdo(self, d):
        f = foto(d.get("foto"), 2_800_000)
        if not f:
            raise No(400, "foto")
        self.envio(d, "foto", f=f, quien=texto(d.get("quien"), 40), anio=re.sub(r"\D", "", str(d.get("anio") or ""))[:4])

    def quitar(self, d):
        with bd.usa():
            bd("UPDATE envio SET tipo = 'quitar', t = '', a = '', a_pid = '', foto = '', quien = '', anio = '', n = %s WHERE k = %s AND id = %s AND tipo <> 'quitar'",
               bd.siguiente(), str(d.get("k")), d["id"])
            mias = bd("SELECT COUNT(*) FROM envio WHERE id = %s AND tipo <> 'quitar'", d["id"])[0][0]
        avisa()
        self.manda({"ok": True, "mias": mias})


class Casa(ThreadingHTTPServer):
    daemon_threads, request_queue_size = True, 64

    def handle_error(self, request, client_address):
        pass


if __name__ == "__main__":
    print("Noche de juegos lista", flush=True)
    Casa((os.environ.get("ANFITRION", "0.0.0.0"), int(os.environ.get("PORT", "10000"))), Puerta).serve_forever()
