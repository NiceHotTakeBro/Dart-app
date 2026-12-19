#!/usr/bin/env python3
# =============================================================================
#  Dart-Kameras: eigenes Programm auf dem Raspberry Pi (ersetzt die drei Browser-Fenster)
#  Stufe 2: liest die drei Ring-Kameras direkt (OpenCV). Für jede Kamera läuft ein Rechenkern
#           (dart-kern.js unter Node) mit genau der Erkennung aus der Dart-App – ohne Browser,
#           ohne Video-Anzeige. Dieses Programm gibt den Kernen die Bilder und reicht ihre
#           Meldungen ans Tablet weiter.
#
#  Aufbau: Dieses Programm hört nur auf diesem Gerät (127.0.0.1:8771). Die "Brücke" hält die
#  Verbindung zum Tablet und reicht Nachrichten in beide Richtungen durch (GET /out, POST /in).
#  Ab 0.8 ist die Brücke ein eigenes kleines Programm ohne Browser (dart-bruecke.js unter Node);
#  läuft sie auf diesem Pi nicht, nimmt start.sh wie bisher ein Chromium-Fenster (Seite /).
#  Gerechnet wird nur hier und in den Kernen.
# =============================================================================
import base64, collections, glob, http.server, json, os, re, shutil, struct, subprocess, sys, threading, time
import cv2, numpy as np

VERSION = "0.14"
STARTNR = int(time.time() * 1000)                       # daran erkennt die Brücke, dass dieses Programm neu gestartet wurde
PORT = int(os.environ.get("DART_PORT", "8771"))
HOME = os.path.expanduser("~")
DIR = os.path.dirname(os.path.abspath(__file__))
DATEN = os.environ.get("DART_DATEN", os.path.join(HOME, ".dart"))
FAKE = os.environ.get("DART_FAKE", "")
# 0.14: Live-Bild (Lukas 18.12.: „Kann man das auch machen, dass die quasi die ganze Zeit senden? … ohne dass das schlechter wird?“).
#       Das Tablet fragt je Kamera nach einem Standbild ({t:"lvq", n, w, q}) und erst wieder, wenn es angekommen ist. Dieses Programm
#       nimmt das neueste Kamerabild, verkleinert es (Breite w, höchstens 800) und packt es als JPEG ({t:"lv"}). Eigener Faden,
#       höchstens alle LV_MIN s je Kamera; die Rechenkerne bekommen davon nichts mit (Erkennung unverändert). Live-Bilder liegen
#       nicht im Nachreich-Vorrat, sondern gehen beim nächsten Abholen einmal raus. Nur mit Brücke ab 1.2 (meldet lv=1) – sonst
#       antwortet das Programm „no: bruecke“, und das Tablet bleibt bei den Bildern nach jedem Pfeil.
#       Neu im Herzschlag ans Tablet: cpu (Auslastung des Pi in %, alle 2 s gemessen) und Live-Zahlen; alle 5 min auch im Protokoll.
# 0.13: Belichtung (Lukas 16.12., Punkt 4 der Liste): Knopf „Belichtung: Automatik / Fest“ in der App (ab App 108). Kurztest 16.12.:
#       Automatik + Bremse (exposure_dynamic_framerate=1) 15 Bilder/s, ohne Bremse 20, fest 30 ms 23 – dafür dunkler, nichts überstrahlt.
#       „fest“: je Kamera Weißabgleich auf den Wert festhalten, der dem der Automatik am nächsten kommt; Belichtung 30 / 25 / 20 ms
#       probieren, bis in der Bildmitte höchstens 1 % überstrahlt ist (nie dunkler als 20 ms); Bremse aus. Danach den Rechenkern neu
#       starten (frische Vergleichsbilder mit der neuen Helligkeit). Je Kamera gemerkt in ~/.dart/belichtung.json und nach jedem
#       Öffnen der Kamera wieder gesetzt.
#       „auto“ = Auslieferungszustand (auto_exposure 3, Bremse an, Weißabgleich automatisch). Ohne belichtung.json ändert sich nichts.
#       Herzschlag ans Tablet trägt bel (Modus, ms) und fps; Testdaten (imgF) auch.
# 0.12: feste Kamera-Nummern (Lukas 15.12. abends: Kabel an der oberen Kamera war herausgerutscht – der Pi sah nur 2 Kameras und
#       nummerierte sie einfach neu: die untere linke hieß plötzlich „Kamera 1“ und bekam die Einstellungen der oberen (kern1.json)).
#       Jetzt merkt sich das Programm in ~/.dart/kameras.json, welche USB-Buchse welche Kamera ist. Fehlt eine, behalten die anderen
#       ihre Nummer; die fehlende wird klar gemeldet („Kamera 1 (oben) FEHLT …“) und weiter alle 3 s gesucht – sobald sie wieder steckt,
#       läuft sie ohne Neustart weiter. Steckt eine Kamera in einer anderen Buchse, bekommt sie die Nummer der fehlenden.
# 0.11: WLAN im Protokoll (Lukas 13./14.12.: dreimal hing die Verbindung zum Tablet 40–165 s, jedes Mal beim Ziehen der Pfeile).
#       Jede Sekunde /proc/net/wireless lesen: Signal (dBm) und ob das WLAN steht. Sofort ins Protokoll: WLAN weg / wieder da / sehr
#       schwach (unter -80 dBm); alle 5 Minuten Signal und schwächster Wert. Hängt der Pi am Kabel (eth0), steht dort „LAN“.
# 0.10: Bewegungs-Wecker (wie Autodarts: erst billig auf Bewegung prüfen, dann genau auswerten). Wartet ein Rechenkern auf seine
# nächste Ruhe-Prüfung (alle ~0,38 s), schaut dieses Programm alle 0,1 s in ein Mini-Bild (160x90 grau). Ändert sich dort etwas,
# bekommt der Kern sein nächstes Bild sofort ("_wake"). Die Auswertung im Kern ist unverändert; die 0,38-s-Prüfung bleibt als Netz.
LV_MIN = float(os.environ.get("DART_LV_MIN", "0.15"))   # 0.14: höchstens so oft (s) ein Live-Bild je Kamera
MOT = os.environ.get("DART_MOT", "1") != "0" and not os.path.exists(os.path.join(DATEN, "wecker-aus"))   # abschalten: touch ~/.dart/wecker-aus
MOT_DT, MOT_T, MOT_N, MOT_GAP, MOT_FG = 0.1, 14, 4, 0.2, 0.12          # Test ohne Kameras: Ordner mit K1*.jpg/png, K2*, K3*
APPDIR = os.environ.get("DART_APPDIR", "")      # Test: Tablet-App unter /app/ ausliefern
TEST_INVERZ = float(os.environ.get("DART_TEST_INVERZ", "0") or 0)   # Test: Annahme vom Tablet künstlich verzögern (s)

LOG = []
LOCK = threading.Lock()

# 0.13: Belichtung
BELF = os.path.join(DATEN, "belichtung.json")
V4L2 = os.environ.get("DART_V4L2") or shutil.which("v4l2-ctl") or ""
BEL_EXP = [300, 250, 200]                                # Belichtungszeiten zum Probieren (Einheit 100 µs: 300 = 30 ms) – nie dunkler als 20 ms
BEL_WB = [3500, 4000, 4600, 5200, 5800, 6500]            # Weißabgleich-Werte (Kelvin) zum Vergleichen mit der Automatik
BEL_SAT = 0.01                                           # höchstens so viel der Bildmitte darf überstrahlt sein
BEL_WARTE = float(os.environ.get("DART_BEL_WARTE", "0.5"))   # so lange nach einer Änderung warten, bis das Bild sie zeigt (s)

def bel_laden():
    """{"kam": {"1": {"m": "fest", "exp": 300, "wb": 4600}, "2": {"m": "auto"}, …}} – Kamera ohne Eintrag: nie umgestellt (Auslieferung)."""
    try:
        b = json.load(open(BELF))
        if isinstance(b.get("kam"), dict):
            b["kam"] = {k: v for k, v in b["kam"].items() if isinstance(v, dict) and v.get("m") in ("auto", "fest")}
            return b
    except Exception:
        pass
    return {"kam": {}}

BEL = bel_laden()

def bel_speichern():
    try:
        os.makedirs(DATEN, exist_ok=True)
        tmp = BELF + ".neu"
        json.dump(BEL, open(tmp, "w"))
        os.replace(tmp, BELF)
    except Exception as e:
        log("Belichtung speichern: %s" % e)

def bild_werte(f):
    """Mitte des Bildes (dort ist die Scheibe): Anteil überstrahlt (hellster Farbwert >= 250), Helligkeit, Farbverhältnis R/G und B/G."""
    h, w = f.shape[:2]
    g = f[int(h * .08):int(h * .92), int(w * .18):int(w * .82)]
    mx = g.max(axis=2)
    b, gr, r = [float(np.mean(g[:, :, i])) + 1 for i in range(3)]
    return {"sat": float(np.count_nonzero(mx >= 250)) / mx.size, "hell": float(np.mean(mx)), "rg": r / gr, "bg": b / gr}

def hm():
    return time.strftime("%H:%M:%S")

WLANF = os.environ.get("DART_WLAN_FILE", "/proc/net/wireless")

def wlan_lesen():
    """{"if": Name, "dbm": Signal} des ersten WLAN, {"lan": 1} wenn ein Kabel steckt; None = kein WLAN gefunden."""
    w = None
    try:
        for z in open(WLANF).read().splitlines()[2:]:
            t = z.replace(":", " ").split()
            if len(t) >= 4:
                w = {"if": t[0], "dbm": float(t[3].rstrip("."))}
                break
    except Exception:
        w = None
    try:
        for n in sorted(os.listdir("/sys/class/net")):
            if n.startswith(("eth", "en")) and open("/sys/class/net/%s/carrier" % n).read().strip() == "1":
                return {"lan": 1, "if": n, "dbm": (w or {}).get("dbm")}
    except Exception:
        pass
    if w:
        try:
            if open("/sys/class/net/%s/operstate" % w["if"]).read().strip() not in ("up", "unknown"):
                return None
        except Exception:
            pass
    return w

def wlan_text(w):
    if w is None:
        return "WLAN weg"
    if w.get("lan"):
        return "LAN (Kabel)"
    return "WLAN %.0f dBm" % w["dbm"]

def log(text):
    with LOCK:
        LOG.append(hm() + " " + text)
        if len(LOG) > 600:
            del LOG[:200]
    try:
        print(hm(), text, flush=True)
    except Exception:
        pass

def lies_start():
    """Code und Zahlen aus ~/dart-start.sh (dort stehen sie seit der ersten Einrichtung)."""
    code, zahlen = os.environ.get("DART_CODE", ""), [0, 0, 0]
    if os.environ.get("DART_ZAHLEN"):
        return code, [int(v) for v in os.environ["DART_ZAHLEN"].split()][:3]
    try:
        s = open(os.path.join(HOME, "dart-start.sh"), encoding="utf-8", errors="replace").read()
        m = re.search(r'^CODE="?(\d{4})"?', s, re.M)
        if m and not code:
            code = m.group(1)
        m = re.search(r"^ZAHLEN=\(([\d ]+)\)", s, re.M)
        if m:
            z = [int(v) for v in m.group(1).split()][:3]
            zahlen = (z + [0, 0, 0])[:3]
    except Exception as e:
        log("dart-start.sh nicht lesbar: %s" % e)
    return code, zahlen

def kamera_pfade():
    """Je USB-Kamera ein Eintrag (ohne die zusätzlichen 'usbv2'-Namen), feste Reihenfolge nach USB-Buchse."""
    p = sorted(x for x in glob.glob("/dev/v4l/by-path/*-video-index0") if "-usb-" in os.path.basename(x))
    return p[:3]


KMAP = os.path.join(DATEN, "kameras.json")               # 0.12: welche USB-Buchse welche Kamera ist
LAGE = {1: "oben", 2: "unten links", 3: "unten rechts"}
BYPATH = "/dev/v4l/by-path/"


def kname(p):
    return os.path.basename(p).replace("-video-index0", "")


def kamera_zuordnung(pf, speichern=True):
    """0.12: [Pfad Kamera 1, 2, 3] und Protokollzeilen. Gemerkte Buchsen behalten ihre Nummer; eine fehlende Kamera behält ihren
    Pfad (dann sucht ihr Thread weiter), eine neue Buchse füllt die Nummer einer fehlenden. Ohne gemerkte Zuordnung wie bis 0.11."""
    gef = {os.path.basename(p): p for p in pf}
    try:
        alt = json.load(open(KMAP))
        alt = {int(k): str(v) for k, v in alt.items() if str(k) in ("1", "2", "3") and v}
    except Exception:
        alt = {}
    zeilen, nr = [], {}
    for i, b in alt.items():
        if b in gef:
            nr[i] = b
    neu = [b for b in sorted(gef) if b not in nr.values()]
    for i in (1, 2, 3):
        if i not in nr and neu:
            b = neu.pop(0)
            if i in alt:
                zeilen.append("  Kamera %d (%s) steckt jetzt in Anschluss %s (vorher %s)" % (i, LAGE[i], kname(b), kname(alt[i])))
            nr[i] = b
    pfade = []
    for i in (1, 2, 3):
        if i in nr:
            pfade.append(gef[nr[i]])
            zeilen.append("  Kamera %d (%s) = Anschluss %s" % (i, LAGE[i], kname(nr[i])))
        elif i in alt:
            pfade.append(BYPATH + alt[i])
            zeilen.append("  Kamera %d (%s) FEHLT – Anschluss %s meldet keine Kamera (Kabel lose oder nicht eingesteckt?). "
                          "Die anderen behalten ihre Nummer, sie wird weiter gesucht." % (i, LAGE[i], kname(alt[i])))
        else:
            pfade.append("")
            zeilen.append("  Kamera %d (%s) FEHLT" % (i, LAGE[i]))
    if not alt and len(gef) < 3:
        zeilen.append("  Achtung: nur %d Kameras und noch keine gemerkte Zuordnung – die Nummern können vertauscht sein." % len(gef))
    if speichern and len(gef) >= 3 and all(i in nr for i in (1, 2, 3)):
        neu_map = {str(i): nr[i] for i in (1, 2, 3)}
        if neu_map != {str(k): v for k, v in alt.items()}:
            try:
                os.makedirs(DATEN, exist_ok=True)
                json.dump(neu_map, open(KMAP + ".neu", "w"))
                os.replace(KMAP + ".neu", KMAP)
                zeilen.append("  Zuordnung gemerkt (%s)" % KMAP)
            except Exception as e:
                zeilen.append("  Zuordnung nicht gespeichert: %s" % e)
    return pfade, zeilen


class Kamera(threading.Thread):
    """Liest eine Kamera dauernd aus. Das neueste Bild steht in .bild (BGR, 1280x720)."""
    def __init__(self, nr, pfad):
        super().__init__(daemon=True)
        self.nr, self.pfad, self.id = nr, pfad, "K%d" % nr
        self.bild, self.zeit, self.lock = None, 0.0, threading.Lock()
        self.status, self.info, self.fps, self.fehler, self.offen = "aus", "", 0.0, 0, 0
        self.takt = 0.5                                   # ohne Anforderung: so oft wird ein Bild ausgepackt (Vorschau, s)
        self.wunsch = None                                # (Breite, Funktion): nächstes Bild verkleinert an den Rechenkern
        self.wecker, self.klein, self.lm, self.lw, self.lf, self.nweck, self.nmot = None, None, 0.0, 0.0, 0.0, 0, 0

    def anfordern(self, aw, fn):
        self.wunsch = (aw, fn)

    def liefern(self, f):
        w = self.wunsch
        if not w:
            return
        self.wunsch = None
        self.lf = time.monotonic()
        try:
            aw = max(320, min(1280, int(w[0])))
            ah = int(round(aw * f.shape[0] / f.shape[1]))
            g = f if aw == f.shape[1] else cv2.resize(f, (aw, ah), interpolation=cv2.INTER_AREA)
            w[1](aw, ah, cv2.cvtColor(g, cv2.COLOR_BGR2RGBA).tobytes())
        except Exception as e:
            log("Kamera %d: Bild für den Rechenkern: %s" % (self.nr, e))

    def bewegung(self, f, jetzt):
        """Mini-Bild (160x90 grau) mit dem vorigen vergleichen; bei Bewegung den wartenden Rechenkern wecken."""
        try:
            g = cv2.cvtColor(cv2.resize(f, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        except Exception:
            return
        p, self.klein, self.lm = self.klein, g, jetzt
        if p is None or p.shape != g.shape:
            return
        if int(np.count_nonzero(cv2.absdiff(g, p) > MOT_T)) < MOT_N:
            return
        self.nmot += 1
        if self.wecker and not self.wunsch and jetzt - self.lw >= MOT_GAP:
            self.lw = jetzt
            self.nweck += 1
            try:
                self.wecker()
            except Exception:
                pass

    def oeffnen(self):
        if self.pfad.startswith(BYPATH) and not os.path.exists(self.pfad):   # 0.12: Kamera nicht eingesteckt
            return None, "nicht eingesteckt – Anschluss %s meldet keine Kamera (Kabel lose?)" % kname(self.pfad)
        dev = os.path.realpath(self.pfad)
        cap = cv2.VideoCapture(dev, cv2.CAP_V4L2)
        if not cap.isOpened():
            return None, "lässt sich nicht öffnen (%s) – läuft noch ein Browser-Fenster mit dieser Kamera?" % dev
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        cap.set(cv2.CAP_PROP_FPS, 30)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        fc = int(cap.get(cv2.CAP_PROP_FOURCC))
        four = "".join(chr((fc >> 8 * i) & 255) for i in range(4)) if fc > 0 else "?"
        return cap, "%s %dx%d %s %.0f B/s" % (dev, cap.get(cv2.CAP_PROP_FRAME_WIDTH), cap.get(cv2.CAP_PROP_FRAME_HEIGHT), four, cap.get(cv2.CAP_PROP_FPS))

    def run(self):
        if FAKE:
            return self.run_fake()
        while True:
            cap, info = None, ""
            try:
                cap, info = self.oeffnen()
            except Exception as e:
                info = "Fehler beim Öffnen: %s" % e
            if cap is None:
                if self.status != "fehlt" or self.info != info:
                    log("Kamera %d: %s" % (self.nr, info))
                self.status, self.info = "fehlt", info
                time.sleep(3)
                continue
            self.offen += 1
            self.status, self.info, self.fehler = "start", info, 0
            log("Kamera %d geöffnet: %s" % (self.nr, info))
            if BEL["kam"].get(str(self.nr)):
                threading.Thread(target=self.bel_beim_oeffnen, daemon=True).start()
            n, t0, letzt = 0, time.monotonic(), 0.0
            try:
                while True:
                    if not cap.grab():                      # Bild abholen (noch nicht auspacken)
                        self.fehler += 1
                        if self.fehler > 30:
                            break
                        time.sleep(0.05)
                        continue
                    self.fehler = 0
                    n += 1
                    jetzt = time.monotonic()
                    mot = MOT and self.wecker is not None and not self.wunsch and jetzt - self.lm >= MOT_DT
                    if self.wunsch or mot or jetzt - letzt >= self.takt:   # nur auspacken, wenn ein Bild gebraucht wird (spart Rechenzeit)
                        ok, f = cap.retrieve()
                        if ok and f is not None and f.ndim == 3:
                            with self.lock:
                                self.bild, self.zeit = f, jetzt
                            if MOT and self.wecker is not None:
                                self.bewegung(f, jetzt)
                            self.liefern(f)
                            if self.status != "ok":
                                self.status = "ok"
                                log("Kamera %d liefert Bilder (%dx%d)" % (self.nr, f.shape[1], f.shape[0]))
                            letzt = jetzt
                    if jetzt - t0 >= 5:
                        self.fps, n, t0 = n / (jetzt - t0), 0, jetzt
            except Exception as e:
                log("Kamera %d: Fehler beim Lesen: %s" % (self.nr, e))
            try:
                cap.release()
            except Exception:
                pass
            self.status = "fehlt"
            log("Kamera %d: Verbindung verloren – neuer Versuch in 2 s" % self.nr)
            time.sleep(2)

    def run_fake(self):
        dat = sorted(glob.glob(os.path.join(FAKE, "K%d*" % self.nr)))
        bilder = [b for b in (cv2.imread(d) for d in dat) if b is not None]
        if not bilder:
            self.status, self.info = "fehlt", "keine Testbilder"
            return
        self.info, t0 = "Testbilder (%d)" % len(bilder), time.monotonic()
        if BEL["kam"].get(str(self.nr)) and os.environ.get("DART_V4L2"):   # Test: gemerkte Belichtung wie nach dem Öffnen setzen
            threading.Thread(target=self.bel_beim_oeffnen, daemon=True).start()
        dauer, erst = float(os.environ.get("DART_FAKE_T", "1")), float(os.environ.get("DART_FAKE_T0", "0"))
        bilder = [cv2.resize(b, (1280, 720)) for b in bilder]
        while True:
            t = time.monotonic() - t0
            i = 0 if t < erst else min(len(bilder) - 1, int((t - erst) / dauer)) if os.environ.get("DART_FAKE_T0") else int(t / dauer) % len(bilder)
            f = bilder[i]
            if i != getattr(self, "fi", -1):
                self.fi, self.wechsel = i, time.monotonic()
            with self.lock:
                self.bild, self.zeit = f, time.monotonic()
            self.status, self.fps = "ok", 10.0
            jetzt = time.monotonic()
            if MOT and self.wecker is not None and not self.wunsch and jetzt - self.lm >= MOT_DT:
                self.bewegung(f, jetzt)
            self.liefern(f)
            time.sleep(0.05)

    def v4l2(self, *ctrl):
        """Kamera-Einstellungen setzen (v4l2-ctl), der Reihe nach. Rückgabe: Fehlertext oder ""."""
        if not V4L2:
            return "v4l2-ctl fehlt (im Pi-Fenster: sudo apt install -y v4l-utils)"
        dev = os.path.realpath(self.pfad) if self.pfad else ""
        for c in ctrl:
            try:
                r = subprocess.run([V4L2, "-d", dev, "-c", c], capture_output=True, text=True, timeout=5)
                if r.returncode != 0:
                    return "%s: %s" % (c, (r.stderr or r.stdout or "Fehler").strip()[:120])
            except Exception as e:
                return "%s: %s" % (c, e)
        return ""

    def bild_nach(self, t, maxw=3.0):
        """Ein Bild, das mindestens BEL_WARTE s nach dem Zeitpunkt t aufgenommen wurde (die Kamera braucht ein paar Bilder)."""
        ende = time.monotonic() + maxw
        while time.monotonic() < ende:
            with self.lock:
                if self.bild is not None and self.zeit >= t + BEL_WARTE:
                    return self.bild.copy()
            time.sleep(0.05)
        return None

    def bel_info(self):
        k = BEL["kam"].get(str(self.nr)) or {}
        fest = k.get("m") == "fest" and k.get("exp")
        return {"m": "fest" if fest else "auto", "ms": k["exp"] / 10.0 if fest else None, "wb": k.get("wb") if fest else None,
                "busy": 1 if getattr(self, "bel_busy", 0) else 0}

    def bel_auto(self):
        return self.v4l2("auto_exposure=3", "exposure_dynamic_framerate=1", "white_balance_automatic=1")

    def bel_fest_setzen(self, exp, wb):
        e = self.v4l2("exposure_dynamic_framerate=0", "auto_exposure=1", "exposure_time_absolute=%d" % exp)
        if not e and wb:
            e = self.v4l2("white_balance_automatic=0", "white_balance_temperature=%d" % wb)
        return e

    def bel_messen(self):
        """„fest“: Weißabgleich und Belichtung suchen und setzen. Rückgabe (exp, wb, werte, fehler, vorher)."""
        t0 = time.monotonic()
        f = self.bild_nach(t0 - BEL_WARTE, 2.0)
        if f is None:
            return None, None, None, "Kamera liefert kein Bild", None
        vorher = bild_werte(f)
        # Weißabgleich: den Wert nehmen, dessen Farben denen der Automatik am nächsten kommen
        wb, best = None, 1e9
        if not self.v4l2("white_balance_automatic=0"):
            for k in BEL_WB:
                t = time.monotonic()
                if self.v4l2("white_balance_temperature=%d" % k):
                    break
                g = self.bild_nach(t)
                if g is None:
                    continue
                w = bild_werte(g)
                d = abs(np.log(w["rg"] / vorher["rg"])) + abs(np.log(w["bg"] / vorher["bg"]))
                if d < best:
                    wb, best = k, d
            if wb is None:
                self.v4l2("white_balance_automatic=1")
            else:
                self.v4l2("white_balance_temperature=%d" % wb)
        # Belichtung: von 30 ms abwärts, bis höchstens BEL_SAT überstrahlt ist
        e = self.v4l2("exposure_dynamic_framerate=0", "auto_exposure=1")
        if e:
            return None, wb, None, e, vorher
        wahl, werte = None, None
        for x in BEL_EXP:
            t = time.monotonic()
            e = self.v4l2("exposure_time_absolute=%d" % x)
            if e:
                return None, wb, None, e, vorher
            g = self.bild_nach(t)
            if g is None:
                continue
            werte = bild_werte(g)
            wahl = x
            if werte["sat"] <= BEL_SAT:
                break
        if wahl is None:
            return None, wb, None, "keine Bilder während der Messung", vorher
        e = self.v4l2("exposure_time_absolute=%d" % wahl)
        return wahl, wb, werte, e, vorher

    def bel_beim_oeffnen(self):
        """Nach dem Öffnen der Kamera: gemerkte Belichtung wieder setzen (ohne belichtung.json: nichts tun)."""
        if FAKE and not os.environ.get("DART_V4L2"):
            return
        k = BEL["kam"].get(str(self.nr)) or {}
        if k.get("m") == "auto":
            e = self.bel_auto()
            log("Kamera %d: Belichtung Automatik gesetzt%s" % (self.nr, (" – " + e) if e else ""))
        elif k.get("m") == "fest" and k.get("exp"):
            e = self.bel_fest_setzen(k["exp"], k.get("wb"))
            log("Kamera %d: Belichtung fest gesetzt (%.0f ms%s)%s" % (self.nr, k["exp"] / 10.0, (", Weißabgleich %d K" % k["wb"]) if k.get("wb") else "", (" – " + e) if e else ""))

    def aktuell(self, max_alter=3.0):
        with self.lock:
            if self.bild is None or time.monotonic() - self.zeit > max_alter:
                return None
            return self.bild.copy()


def jpeg_url(bild, qual):
    ok, buf = cv2.imencode(".jpg", bild, [cv2.IMWRITE_JPEG_QUALITY, qual])
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode() if ok else ""

def vorschau(k, breite=480):
    f = k.aktuell()
    if f is None:
        return None
    h = int(round(breite * f.shape[0] / f.shape[1]))
    g = cv2.resize(f, (breite, h), interpolation=cv2.INTER_AREA)
    txt = "Kamera %d  %s  neu %s" % (k.nr, hm(), VERSION)
    cv2.putText(g, txt, (8, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3, cv2.LINE_AA)
    cv2.putText(g, txt, (8, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 220, 255), 1, cv2.LINE_AA)
    return g


def zeichne(g, o):
    """Vorschaubild fürs Tablet: Ringe, Feldgrenzen, gelbe 20, gemeldete Pfeile (Lage vom Rechenkern, Anteile 0..1)."""
    h, w = g.shape[:2]
    P = lambda p: (int(round(p[0] * w)), int(round(p[1] * h)))
    try:
        for r in o.get("rings", []):
            cv2.polylines(g, [np.array([P(p) for p in r], np.int32)], True, (60, 220, 60), 1, cv2.LINE_AA)
        for l in o.get("lines", []):
            cv2.line(g, P(l[:2]), P(l[2:4]), (60, 220, 60), 1, cv2.LINE_AA)
        for m in o.get("marks", []):
            x, y = P(m[:2])
            cv2.drawMarker(g, (x, y), (255, 0, 255), cv2.MARKER_CROSS, 14, 2, cv2.LINE_AA)
            cv2.putText(g, "%s %s" % (m[2], m[3]), (x + 8, y - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 0, 255), 1, cv2.LINE_AA)
        if o.get("p20"):
            x, y = P(o["p20"])
            cv2.circle(g, (x, y), 13, (0, 0, 0), -1, cv2.LINE_AA)
            cv2.circle(g, (x, y), 12, (0, 212, 255), 2, cv2.LINE_AA)
            cv2.putText(g, "20", (x - 9, y + 5), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 212, 255), 1, cv2.LINE_AA)
    except Exception as e:
        log("Vorschau zeichnen: %s" % e)
    return g


class Kern:
    """Ein Rechenkern (Node) für eine Kamera: bekommt Bilder, liefert Meldungen."""
    def __init__(self, Z, k):
        self.Z, self.k, self.p, self.wl = Z, k, None, threading.Lock()
        self.hb, self.cal, self.st, self.ms, self.starts, self.recimg = 0.0, False, "", 0, 0, {}
        # Ab 0.5 schreibt ein eigener Faden in den Rechenkern. Wer etwas schicken will (Tablet-Nachricht, Kamerabild),
        # legt es nur ab und ist sofort fertig – rechnet der Kern gerade, muss niemand warten (vorher konnten dabei
        # die Leitungen der Brücke volllaufen).
        self.q, self.fr, self.ev, self.t_start = collections.deque(maxlen=400), None, threading.Event(), time.monotonic()
        threading.Thread(target=self.schreiber, daemon=True).start()
        threading.Thread(target=self.lauf, daemon=True).start()
        k.wecker = lambda: self.nachricht({"t": "_wake"}) if self.lebt() else None

    def lebt(self):
        return self.p is not None and self.p.poll() is None and time.monotonic() - self.hb < 6

    def schreibe(self, art, daten):
        with self.wl:
            if art == b"F":
                self.fr = daten                            # von den Bildern zählt nur das neueste
            else:
                self.q.append(daten)
        self.ev.set()

    def schreiber(self):
        while True:
            self.ev.wait(1.0)
            self.ev.clear()
            while True:
                with self.wl:
                    if self.q:
                        art, d = b"M", self.q.popleft()
                    elif self.fr is not None:
                        art, d, self.fr = b"F", self.fr, None
                    else:
                        break
                p = self.p
                if p is None or p.poll() is not None:
                    continue
                t0 = time.monotonic()
                try:
                    p.stdin.write(art + struct.pack("<I", len(d)) + d)
                    p.stdin.flush()
                except Exception:
                    pass
                if time.monotonic() - t0 > 8 and time.monotonic() - self.t_start > 60:     # (gleich nach dem Start rechnet er sich erst ein)
                    log("Kamera %d: Rechenkern nahm %.0f s lang nichts an" % (self.k.nr, time.monotonic() - t0))

    def bild(self, w, h, rgba):
        self.schreibe(b"F", struct.pack("<HH", w, h) + rgba)

    def nachricht(self, m):
        self.schreibe(b"M", json.dumps(m).encode())

    def lauf(self):
        Z, k = self.Z, self.k
        node, app, kern = shutil.which("node") or shutil.which("nodejs"), os.path.join(DIR, "app.js"), os.path.join(DIR, "dart-kern.js")
        while True:
            if not node or not os.path.isfile(app) or not os.path.isfile(kern):
                if not self.starts:
                    log("Kamera %d: Rechenkern kann nicht starten (%s)" % (k.nr, "Node fehlt" if not node else "app.js oder dart-kern.js fehlt"))
                self.starts = 1
                time.sleep(10)
                node = shutil.which("node") or shutil.which("nodejs")
                continue
            os.makedirs(DATEN, exist_ok=True)
            with self.wl:                                  # Reste für den alten Kern verwerfen
                self.q.clear()
                self.fr = None
            try:
                err = open(os.path.join(DATEN, "kern%d.log" % k.nr), "ab")
                self.p = subprocess.Popen([node, "--max-old-space-size=700", kern, app, str(k.nr), str(Z.zahlen[k.nr - 1]), Z.code or "0000",
                                           os.path.join(DATEN, "kern%d.json" % k.nr)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
            except Exception as e:
                log("Kamera %d: Rechenkern-Start fehlgeschlagen: %s" % (k.nr, e))
                time.sleep(5)
                continue
            self.starts += 1
            self.t_start = time.monotonic()
            log("Kamera %d: Rechenkern gestartet" % k.nr)
            try:
                for zeile in self.p.stdout:
                    try:
                        m = json.loads(zeile)
                    except Exception:
                        continue
                    self.von_kern(m)
            except Exception as e:
                log("Kamera %d: Rechenkern-Leitung: %s" % (k.nr, e))
            try:
                self.p.kill()
            except Exception:
                pass
            log("Kamera %d: Rechenkern beendet – Neustart in 3 s" % k.nr)
            time.sleep(3)

    def von_kern(self, m):
        Z, k, t = self.Z, self.k, m.get("t")
        if t == "_f":                                      # Kern möchte das nächste Bild
            k.anfordern(m.get("aw", 800), self.bild)
            return
        if t == "_err":
            log("Kamera %d: Kern-Fehler (%s): %s" % (k.nr, m.get("wo"), str(m.get("e"))[:300]))
            return
        if t == "_rec":                                    # Bild zu einem Testdaten-Eintrag merken + kleine Kopie ans Tablet (Sicherung)
            f = k.aktuell(5)
            if f is not None:
                self.recimg[m["n"]] = jpeg_url(f, 80)
                for alt in [n for n in self.recimg if n <= m["n"] - 22]:
                    del self.recimg[alt]
                r = dict(m.get("r") or {})
                r.update(img=jpeg_url(cv2.resize(f, (800, 450), interpolation=cv2.INTER_AREA), 70), w=800, h=450)
                Z.sende(k.nr, {"t": "rb", "id": k.id, "r": r, "z": m.get("z", 0)})
            return
        if t == "dart" and FAKE and getattr(k, "wechsel", 0):
            log("Kamera %d: Meldung %d ms nach Bildwechsel (Testbilder)" % (k.nr, round(1000 * (time.monotonic() - k.wechsel))))
        if t in ("hb", "hello"):
            self.hb, self.cal, self.st = time.monotonic(), bool(m.get("cal")), m.get("st", "")
            self.ms = m.get("ms", self.ms)
            if k.status != "ok":
                m["st"], m["cal"] = "off", False
            m["bel"], m["fps"] = k.bel_info(), round(k.fps, 1)
            m["cpu"], m["lvn"] = Z.cpu, Z.lvst["n"]                 # 0.14
        elif t == "img" and isinstance(m.get("data"), str) and m["data"].startswith("@"):
            g = vorschau(k)
            if g is None:
                m = {"t": "img", "id": k.id, "data": "", "why": "Kamera liefert kein Bild (%s)" % (k.info or k.status)}
            else:
                try:
                    zeichne(g, json.loads(m["data"][1:]))
                except Exception:
                    pass
                m["data"] = jpeg_url(g, 60)
        elif t == "imgF":
            f = k.aktuell(5)
            m["data"] = jpeg_url(f, 90) if f is not None else ""
            m["w"], m["h"] = (0, 0) if f is None else (f.shape[1], f.shape[0])
            for r in m.get("rec") or []:
                if isinstance(r.get("img"), str) and r["img"].startswith("@"):
                    r["img"] = self.recimg.get(int(r["img"][1:] or 0), "")
            m["rec"] = [r for r in (m.get("rec") or []) if r.get("img")]
            m["neu"], m["kamera"] = VERSION, k.info
            m["bel"], m["fps"] = k.bel_info(), round(k.fps, 1)
            with LOCK:
                m["pilog"] = LOG[-150:]                    # Protokoll dieses Programms (Brücke, Kameras, Rechenkerne)
        Z.sende(k.nr, m)


class Zentrale:
    """Verteiler: Tablet <-> Brücke <-> dieses Programm <-> Rechenkerne. Je Kamera eine eigene Verbindung zum Tablet (wie bisher je Fenster)."""
    def __init__(self, kams, code, zahlen):
        self.kams, self.code, self.zahlen = kams, code, zahlen
        self.aus, self.nr, self.cond = [], 0, threading.Condition()
        self.bruecke, self.tablet, self.verb, self.aus_zeit = 0.0, 0.0, 0, 0.0
        self.br = {"lag": 0, "vis": "?", "q": 0, "buf": 0, "maxlag": 0, "lv": False}  # was die Brücke über sich meldet (zur Fehlersuche)
        self.br_in = 0.0                                   # wann zuletzt etwas von der Brücke kam (/in)
        # Ab 0.7: Was die Brücke nicht abgeholt hat (Brücke hing) oder nicht zustellen konnte (Verbindung zu), wird nachgereicht,
        # sobald die Verbindung dieser Kamera wieder steht – nur Pfeil- und Zieh-Meldungen der letzten 90 s, in der richtigen Reihenfolge.
        self.br_cur = 0                                    # bis zu dieser Nummer hat die Brücke alles abgeholt
        self.weg = {}                                      # Kamera -> ("nr", Nummer) bzw. ("zeit", Zeitpunkt): ab da nicht zugestellt
        self.kerne = [] if os.environ.get("DART_OHNE_KERN") else [Kern(self, k) for k in kams]
        # 0.14: Live-Bild
        self.lvaus, self.lvfrag, self.lvc = [], {}, threading.Condition()
        self.lvst = {"n": 0, "ms": 0.0, "kb": 0.0, "n5": 0, "ms5": 0.0, "kb5": 0.0}
        self.cpu, self.cpu_alt = None, None
        threading.Thread(target=self.live_lauf, daemon=True).start()
        threading.Thread(target=self.takt, daemon=True).start()

    def sende(self, knr, m):
        with self.cond:
            self.nr += 1
            self.aus.append((self.nr, {"k": knr, "m": m}, time.monotonic()))
            # Brücke weg: alte Nachrichten verwerfen. Ab 0.9 größer (3000 statt 600): die Kameras melden jetzt jede Prüfung ohne Fund
            # („ck“, zusammen etwa 8 Meldungen je Sekunde) – mit 600 hätte der Vorrat für das Nachreichen (90 s) nur noch gut 35 s gereicht.
            if len(self.aus) > 3000:
                del self.aus[:1500]
            self.cond.notify_all()

    def hole(self, ab, warte=4.0):                     # 4 s statt 8 s: der Wächter merkt eine hängende Brücke schneller
        ende = time.monotonic() + warte
        with self.cond:
            if ab <= 0:                                    # Brücke frisch gestartet: alte Nachrichten nicht nachliefern (Tablet ist eh neu verbunden)
                ab = max(0, self.nr - 3)
            elif ab > self.nr:                             # Programm wurde neu gestartet: Zählung beginnt von vorn
                ab = 0
            while True:
                neu = [m for n, m, z in self.aus if n > ab]
                if self.lvaus:                             # 0.14: Live-Bilder einmal mitgeben (hinter den Meldungen), nicht aufheben
                    neu, self.lvaus = neu + self.lvaus, []
                if neu or time.monotonic() >= ende:
                    return self.nr, neu
                self.cond.wait(max(0.05, ende - time.monotonic()))

    NACH = ("dart", "pull")

    def nachreichen(self, knr):
        """Verbindung dieser Kamera steht wieder: Pfeil-/Zieh-Meldungen nachreichen, die das Tablet nicht bekommen hat."""
        w = self.weg.pop(knr, None)
        if not w:
            return
        jetzt = time.monotonic()
        with self.cond:
            alt = [(n, e["m"]) for n, e, z in self.aus if e["k"] == knr and jetzt - z < 90 and isinstance(e["m"], dict)
                   and e["m"].get("t") in self.NACH and ((w[0] == "nr" and n > w[1]) or (w[0] == "zeit" and z >= w[1]))]
        if not alt:
            return
        def los():
            for n, m in alt:
                self.sende(knr, dict(m, nach=1))
            log("Kamera %d: %d Meldung(en) aus der Pause nachgereicht (%s)" % (knr, len(alt), ", ".join(
                str(m.get("t")) + ("" if m.get("t") != "dart" else " " + str(m.get("p", ""))[:16]) for n, m in alt)))
        threading.Timer(1.0, los).start()                  # kurz warten: erst meldet sich die Kamera beim Tablet an

    def brueckenbericht(self, arg):
        b = self.br
        try:
            lag = int(float(arg.get("lag", "0") or 0))
            b.update(lag=lag, vis=arg.get("vis", "?")[:12], q=int(arg.get("q", "0") or 0), buf=int(float(arg.get("buf", "0") or 0)), lv=arg.get("lv") == "1")
            b["maxlag"] = max(b["maxlag"], lag)
            if lag > 3000:
                log("Brücke stockte %.1f s (Seite %s)" % (lag / 1000, b["vis"]))
        except Exception:
            pass

    # ---- 0.14: Live-Bild ----
    def live_frage(self, k, m):
        if not self.br.get("lv"):                          # Brücke ohne Live-Bild (alt oder im Browser): Tablet bleibt bei den Pfeil-Bildern
            self.sende(k.nr, {"t": "lv", "id": k.id, "n": m.get("n"), "no": "bruecke"})
            return
        with self.lvc:
            self.lvfrag[k.nr] = m
            self.lvc.notify_all()

    def live_lauf(self):
        letzt, fehler = {}, 0
        while True:
            with self.lvc:
                while not self.lvfrag:
                    self.lvc.wait()
                jetzt = time.monotonic()
                bereit = [nr for nr in self.lvfrag if jetzt - letzt.get(nr, -9) >= LV_MIN]
                if not bereit:
                    self.lvc.wait(max(0.01, min(LV_MIN - (jetzt - letzt.get(nr, -9)) for nr in self.lvfrag)))
                    continue
                auftraege = [(nr, self.lvfrag.pop(nr)) for nr in sorted(bereit)]
            for nr, m in auftraege:
                letzt[nr] = time.monotonic()
                k = self.kams[nr - 1]
                try:
                    f = k.aktuell(1.5)
                    if f is None:
                        self.sende(nr, {"t": "lv", "id": k.id, "n": m.get("n"), "no": "kein Bild"})
                        continue
                    w = max(160, min(800, int(m.get("w") or 800)))
                    q = max(40, min(85, int(m.get("q") or 70)))
                    h = int(round(w * f.shape[0] / float(f.shape[1])))
                    t0 = time.perf_counter()
                    ok, buf = cv2.imencode(".jpg", cv2.resize(f, (w, h), interpolation=cv2.INTER_AREA), [cv2.IMWRITE_JPEG_QUALITY, q])
                    dt = (time.perf_counter() - t0) * 1000
                    if not ok:
                        continue
                    b = buf.tobytes()
                    st = self.lvst
                    st["n"] += 1; st["ms"] += dt; st["kb"] += len(b) / 1024.0
                    st["n5"] += 1; st["ms5"] += dt; st["kb5"] += len(b) / 1024.0
                    lv = {"k": nr, "m": {"t": "lv", "id": k.id, "n": m.get("n"), "at": int(time.time() * 1000), "w": w, "h": h,
                                          "img": "data:image/jpeg;base64," + base64.b64encode(b).decode("ascii")}}
                    with self.cond:
                        self.lvaus = [e for e in self.lvaus if e["k"] != nr] + [lv]   # je Kamera nur das neueste
                        self.cond.notify_all()
                except Exception as e:
                    fehler += 1
                    if fehler <= 5:
                        log("Kamera %d: Live-Bild: %s" % (nr, e))

    def cpu_messen(self):
        """Auslastung des ganzen Pi in % seit der letzten Messung (aus /proc/stat)."""
        try:
            v = [int(x) for x in open("/proc/stat").readline().split()[1:]]
            leer, alles = v[3] + (v[4] if len(v) > 4 else 0), sum(v[:8])
            if self.cpu_alt and alles > self.cpu_alt[1]:
                self.cpu = round(100.0 * (1 - (leer - self.cpu_alt[0]) / float(alles - self.cpu_alt[1])))
            self.cpu_alt = (leer, alles)
        except Exception:
            self.cpu = None

    def kern(self, knr):
        return self.kerne[knr - 1] if 1 <= knr <= len(self.kerne) else None

    def hallo(self, k, art="hb"):
        return {"t": art, "id": k.id, "role": "side", "cal": False, "st": "off" if k.status != "ok" else "search",
                "zahl": self.zahlen[k.nr - 1], "neu": VERSION, "bel": k.bel_info(), "fps": round(k.fps, 1)}

    def bel_umstellen(self, k, modus):
        """Belichtung einer Kamera umstellen (eigener Faden; die Kamera liest dabei weiter Bilder)."""
        if getattr(k, "bel_busy", 0):
            return
        k.bel_busy = 1
        def lauf():
            try:
                t0 = time.monotonic()
                if FAKE and not os.environ.get("DART_V4L2"):
                    exp, wb, werte, e, vorher = (300 if modus == "fest" else None), None, None, "", None
                elif modus == "auto":
                    exp, wb, werte, vorher = None, None, None, None
                    e = k.bel_auto()
                else:
                    exp, wb, werte, e, vorher = k.bel_messen()
                    if e:
                        k.bel_auto()                       # halb umgestellt? lieber zurück auf den Auslieferungszustand
                if not e:
                    BEL["kam"][str(k.nr)] = {"m": "fest", "exp": exp, "wb": wb} if modus == "fest" else {"m": "auto"}
                    bel_speichern()
                txt = ("Automatik" if modus == "auto" else "fest %.0f ms%s" % (exp / 10.0, (", Weißabgleich %d K" % wb) if wb else "") if exp else "fest")
                if werte and vorher:
                    txt += (" | Bildmitte überstrahlt vorher %.1f %%, jetzt %.1f %%; Helligkeit vorher %.0f, jetzt %.0f" % (100 * vorher["sat"], 100 * werte["sat"], vorher["hell"], werte["hell"])).replace(".", ",")
                log("Kamera %d: Belichtung %s%s (%.1f s)" % (k.nr, txt, (" – FEHLER " + e) if e else "", time.monotonic() - t0))
                kn = self.kern(k.nr)
                if not e and kn and kn.p is not None and kn.p.poll() is None:
                    log("Kamera %d: Rechenkern startet neu (frische Vergleichsbilder mit der neuen Belichtung)" % k.nr)
                    try:
                        kn.p.kill()
                    except Exception:
                        pass
                self.sende(k.nr, {"t": "bel", "id": k.id, "m": modus, "ok": 0 if e else 1, "why": e, "ms": (exp / 10.0) if exp else None, "wb": wb,
                                  "sat": round(100 * werte["sat"], 2) if werte else None, "hell": round(werte["hell"]) if werte else None,
                                  "vsat": round(100 * vorher["sat"], 2) if vorher else None, "vhell": round(vorher["hell"]) if vorher else None,
                                  "fps": round(k.fps, 1), "neu": VERSION})
            except Exception as ex:
                log("Kamera %d: Belichtung umstellen: %s" % (k.nr, ex))
                self.sende(k.nr, {"t": "bel", "id": k.id, "m": modus, "ok": 0, "why": str(ex)[:120], "neu": VERSION})
            finally:
                k.bel_busy = 0
        threading.Thread(target=lauf, daemon=True).start()

    def takt(self):
        start, letzter, lastlog = time.monotonic(), 0.0, time.monotonic()
        self.wlz, self.wlz_min, self.wlz_weg, self.wlz_schw = wlan_lesen(), None, 0.0, False
        n_takt = 0
        while True:
            time.sleep(1)
            jetzt = time.monotonic()
            n_takt += 1
            if n_takt % 2 == 0:
                self.cpu_messen()
            # 0.11: WLAN beobachten – Wechsel sofort ins Protokoll
            try:
                w = wlan_lesen()
                if w is None and self.wlz is not None:
                    self.wlz_weg = jetzt
                    log("WLAN weg (vorher %s)" % wlan_text(self.wlz))
                elif w is not None and self.wlz is None and self.wlz_weg:
                    log("WLAN wieder da nach %.0f s (%s)" % (jetzt - self.wlz_weg, wlan_text(w)))
                if w is not None and not w.get("lan") and w.get("dbm") is not None:
                    if self.wlz_min is None or w["dbm"] < self.wlz_min:
                        self.wlz_min = w["dbm"]
                    if w["dbm"] < -80 and not self.wlz_schw:
                        self.wlz_schw = True
                        log("WLAN sehr schwach: %.0f dBm" % w["dbm"])
                    elif w["dbm"] >= -75 and self.wlz_schw:
                        self.wlz_schw = False
                        log("WLAN wieder besser: %.0f dBm" % w["dbm"])
                self.wlz = w
            except Exception:
                pass
            if jetzt - lastlog >= 300:
                lastlog = jetzt
                try:
                    la = open("/proc/loadavg").read().split()[0]
                except Exception:
                    la = "?"
                try:
                    te = subprocess.run(["vcgencmd", "measure_temp"], capture_output=True, text=True, timeout=2).stdout.strip().replace("temp=", "") or "?"
                except Exception:
                    te = "?"
                wt = wlan_text(self.wlz) + (" (schwächster Wert %.0f dBm)" % self.wlz_min if self.wlz_min is not None and self.wlz and not self.wlz.get("lan") else "")
                self.wlz_min = None
                st = self.lvst
                lv = ("Live-Bilder %d (je %.1f ms, %.0f kB)" % (st["n5"], st["ms5"] / st["n5"], st["kb5"] / st["n5"])) if st["n5"] else "Live-Bilder 0"
                st["n5"], st["ms5"], st["kb5"] = 0, 0.0, 0.0
                log("Last %s | CPU %s %% | Temperatur %s | %s | Bewegungs-Wecker %s | %s" % (la, self.cpu if self.cpu is not None else "?", te, wt, " ".join("K%d %d/%d" % (k.nr, k.nweck, k.nmot) for k in self.kams), lv))
            # Wächter: meldet sich die Brücke 12 s lang nicht (Browser eingefroren oder abgestürzt), wird sie beendet – der Start-Wächter öffnet sie neu.
            # Die Brücke ohne Browser fragt spätestens alle 4 s neu ab und startet in 1–2 s: dort reichen 9 s.
            if jetzt - start > 45 and jetzt - max(self.bruecke, letzter) > (9 if self.br.get("vis") == "node" else 12):
                letzter = jetzt
                for k in self.kams:                        # alles, was die Brücke nicht mehr abgeholt hat, später nachreichen
                    if k.nr not in self.weg:
                        self.weg[k.nr] = ("nr", self.br_cur)
                b = self.br
                log("Brücke meldet sich nicht – wird neu gestartet (letzte Abfrage vor %.0f s, letzte Nachricht von ihr vor %s, "
                    "zuletzt gemeldet: %s, Stocken bis %d ms, Warteschlange %d, Puffer %d)" % (
                        jetzt - self.bruecke, ("%.0f s" % (jetzt - self.br_in)) if self.br_in else "–", b["vis"], b["lag"], b["q"], b["buf"]))
                for z in bruecke_log_ende():
                    log("  Brücke: " + z)
                try:
                    subprocess.call(["pkill", "-9", "-f", "--", "--user-data-dir=" + os.path.join(DATEN, "bruecke")])
                except Exception:
                    pass
                try:                                       # Brücke ohne Browser (ab 0.8)
                    subprocess.call(["pkill", "-9", "-f", "--", "dart-bruecke.js"])
                except Exception:
                    pass
            # Wächter für die Rechenkerne: kommt von einem 45 s lang kein Lebenszeichen, hängt er – beenden, er startet dann neu
            for kn in self.kerne:
                p = kn.p
                if p is not None and p.poll() is None and kn.hb and jetzt - kn.hb > 45 and jetzt - kn.t_start > 90:
                    log("Kamera %d: Rechenkern antwortet seit %.0f s nicht – wird neu gestartet" % (kn.k.nr, jetzt - kn.hb))
                    kn.hb = jetzt
                    try:
                        p.kill()
                    except Exception:
                        pass
            if time.monotonic() - self.bruecke < 12 and self.verb:
                for k in self.kams:                        # Kamera ohne laufenden Rechenkern meldet sich selbst (als "noch nicht bereit")
                    kn = self.kern(k.nr)
                    if not (kn and kn.lebt()):
                        self.sende(k.nr, self.hallo(k))

    def empfang(self, m, knr):
        t = m.get("t") if isinstance(m, dict) else None
        self.br_in = time.monotonic()
        if t == "_br":                                     # die Brücke meldet etwas über sich (eingefroren, unsichtbar …)
            log("Brücke: %s (%s)" % (str(m.get("e"))[:40], str(m.get("vis"))[:20]))
            return
        k = self.kams[max(1, min(3, knr)) - 1]
        kn = self.kern(k.nr)
        if t in ("hb", "hello"):                           # Herzschlag vom Tablet: nur merken – der Rechenkern braucht ihn nicht
            self.tablet = time.monotonic()
            return
        if t == "_open":
            log("Kamera %d: Verbindung zum Tablet steht" % k.nr)
            if not (kn and kn.lebt()):
                self.sende(k.nr, self.hallo(k, "hello"))
            self.nachreichen(k.nr)
        if t == "_zu":
            log("Kamera %d: Verbindung zum Tablet getrennt" % k.nr)
            if k.nr not in self.weg:
                self.weg[k.nr] = ("zeit", time.monotonic() - 0.5)
            return
        if t == "bel":                                     # 0.13: Belichtung umstellen (kommt je Kamera-Verbindung einmal)
            if m.get("m") in ("auto", "fest"):
                log("Kamera %d: Tablet möchte Belichtung %s" % (k.nr, "Automatik" if m["m"] == "auto" else "fest"))
                self.bel_umstellen(k, m["m"])
            return
        if t == "aus":                                     # "Pi herunterfahren" (kommt je Verbindung einmal – nur einmal ausführen)
            if time.monotonic() - self.aus_zeit > 20:
                self.aus_zeit = time.monotonic()
                log("Herunterfahren angefordert")
                self.sende(k.nr, {"t": "ausok", "id": k.id})
                threading.Timer(1.5, herunterfahren).start()
            return
        if t == "lvq":                                     # 0.14: Live-Bild – macht dieses Programm, nicht der Rechenkern
            self.live_frage(k, m)
            return
        if kn and kn.lebt():
            kn.nachricht(m)
            return
        # ohne Rechenkern: Bilder trotzdem zeigen
        if t == "snap":
            g = vorschau(k)
            self.sende(k.nr, {"t": "img", "id": k.id, "data": jpeg_url(g, 60)} if g is not None
                       else {"t": "img", "id": k.id, "data": "", "why": "Kamera liefert kein Bild (%s)" % (k.info or k.status)})
        elif t == "snapF":
            with LOCK:
                lg = LOG[-120:]
            f = k.aktuell()
            self.sende(k.nr, {"t": "imgF", "id": k.id, "data": jpeg_url(f, 90) if f is not None else "", "cal": None,
                              "zahl": self.zahlen[k.nr - 1], "w": 0 if f is None else f.shape[1], "h": 0 if f is None else f.shape[0],
                              "st": k.status, "aw": 1280, "log": lg, "rec": [], "turn": [], "neu": VERSION, "kamera": k.info})


def bruecke_log_ende(n=6):
    """Die letzten Zeilen, die der Brücken-Browser selbst geschrieben hat (aus der letzten Minute) – zur Fehlersuche."""
    p = os.path.join(DATEN, "bruecke.log")
    try:
        if time.time() - os.path.getmtime(p) > 90:
            return []
        with open(p, "rb") as f:
            f.seek(max(0, os.path.getsize(p) - 6000))
            z = [x.strip() for x in f.read().decode("utf-8", "replace").splitlines() if x.strip()]
        return [x[:220] for x in z[-n:]]
    except Exception:
        return []


def herunterfahren():
    if os.environ.get("DART_AUS_TEST"):
        open(os.environ["DART_AUS_TEST"], "w").write("aus")
        return
    for cmd in (["sudo", "-n", "shutdown", "-h", "now"], ["systemctl", "poweroff"]):
        try:
            if subprocess.call(cmd) == 0:
                return
        except Exception:
            pass


BRUECKE = r"""<!doctype html><html lang="de"><head><meta charset="utf-8"><title>Dart-Brücke</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{font-family:Arial,sans-serif;margin:10px;background:#111;color:#eee}h1{font-size:18px;margin:0 0 6px}
#st{font-weight:700;padding:6px 10px;border-radius:8px;display:inline-block;background:#b7791f}#st.ok{background:#1a7f4b}
img{width:100%;border-radius:6px;display:block;margin-top:6px;background:#000;min-height:60px}.mu{color:#aaa;font-size:13px;margin-top:6px}pre{font-size:11px;white-space:pre-wrap;color:#bbb}</style></head><body>
<h1>Dart-Kameras · neues Programm __VERSION__</h1><div id="st">startet …</div>
<div class="mu">Dieses Fenster hält nur die Verbindung zum Tablet (Code __CODE__). Bitte offen lassen.</div>
<img id="b1"><img id="b2"><img id="b3"><pre id="lg"></pre>
<script>
const CODE="__CODE__",V={};let CUR=0,NTX=0,NRX=0,MSG="",LAG=0,LT=Date.now();
// Stockt diese Seite (Rechner beschäftigt, Browser bremst sie)? Wird bei jeder Abfrage mitgemeldet.
setInterval(()=>{const n=Date.now();LAG=Math.max(LAG,n-LT-500);LT=n},500);
for(const e of ["freeze","resume","visibilitychange"])document.addEventListener(e,()=>post({t:"_br",e,vis:document.visibilityState},0));
const st=()=>{const n=[1,2,3].filter(k=>V[k]&&V[k].c&&V[k].c.open).length,e=document.getElementById("st");e.textContent=n==3?"Tablet verbunden (3 Kameras)":n?"Tablet verbunden ("+n+" von 3 Kameras)":(MSG||"Suche das Tablet …");e.className=n==3?"ok":""};
// Nachrichten vom Tablet: gesammelt und immer nur EINE Sendung zur Zeit – so bleibt die Abfrage-Leitung (/out) immer frei.
const IQ=[];let INF=0;
function post(m,k){IQ.push([k,m]);if(IQ.length>600)IQ.splice(0,IQ.length-600);flush()}
async function flush(){if(INF||!IQ.length)return;INF=1;const b=IQ.splice(0,IQ.length);
 try{const ac=new AbortController(),to=setTimeout(()=>ac.abort(),10000);await fetch("/in",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({b}),signal:ac.signal});clearTimeout(to)}catch(e){}
 INF=0;if(IQ.length)setTimeout(flush,0)}
function bufMax(){let b=0;for(const k of [1,2,3]){const c=V[k]&&V[k].c;if(c&&c.open){try{b=Math.max(b,(c.dataChannel&&c.dataChannel.bufferedAmount)||0,(c.bufferSize||0)*16000)}catch(e){}}}return b}
function csend(c,o){const j=JSON.stringify(o);if(j.length<=4000){c.send(o);return}const k=Date.now().toString(36)+Math.random().toString(36).slice(2,6),n=Math.ceil(j.length/4000);for(let i=0;i<n;i++)c.send({t:"pt",k,i,n,d:j.slice(i*4000,(i+1)*4000)})}
function rx(k,m){const v=V[k];v.rx=Date.now();NRX++;if(!m||typeof m!="object")return;
 if(m.t=="pt"&&typeof m.k=="string"&&m.n>0&&m.n<8000){const B=v.pt[m.k]||(v.pt[m.k]={p:[],c:0});if(B.p[m.i]==null){B.p[m.i]=String(m.d);B.c++}if(B.c>=m.n){delete v.pt[m.k];let o=null;try{o=JSON.parse(B.p.join(""))}catch(e){}if(o)post(o,k)}return}
 post(m,k)}
function dial(k){const v=V[k];if(!v.p||v.p.destroyed||(v.c&&v.c.open))return;try{const c=v.p.connect("ldart-"+CODE,{reliable:true,serialization:"json"});if(v.c&&v.c!==c){try{v.c.close()}catch(e){}}v.c=c;
 c.on("open",()=>{v.rx=Date.now();MSG="";st();post({t:"_open"},k)});c.on("data",m=>rx(k,m));c.on("close",()=>{if(v.c===c){st();post({t:"_zu"},k)}});c.on("error",()=>{})}catch(e){}}
function mk(k){const v=V[k]=V[k]||{pt:{},rx:0};v.c=null;v.p=new Peer({debug:0});v.p.on("open",()=>dial(k));v.p.on("error",e=>{MSG=e.type=="peer-unavailable"?"Tablet nicht gefunden – ist die App dort offen? Ich versuche es weiter …":"Verbindungsproblem ("+e.type+") – versuche es weiter …";st()});v.p.on("disconnected",()=>{try{v.p.reconnect()}catch(e){}})}
function start(){if(!window.Peer){MSG="Verbindungs-Bibliothek fehlt (Internet?)";st();setTimeout(()=>location.reload(),15000);return}
 if(!/^\d{4}$/.test(CODE)){MSG="Kein Code gefunden (dart-start.sh)";st();return}for(const k of [1,2,3])mk(k);st()}
setInterval(()=>{const now=Date.now();for(const k of [1,2,3]){const v=V[k];if(!v||!v.p)continue;if(v.p.destroyed){mk(k);continue}if(v.p.disconnected){try{v.p.reconnect()}catch(e){}continue}
 if(v.c&&v.c.open&&v.rx&&now-v.rx>15000){try{v.c.close()}catch(e){}v.c=null;v.rx=now}dial(k)}st()},5000);
async function pump(){for(;;){try{const n=[1,2,3].filter(k=>V[k]&&V[k].c&&V[k].c.open).length;const ac=new AbortController(),to=setTimeout(()=>ac.abort(),7000);
 const r=await fetch("/out?c="+CUR+"&v="+n+"&lag="+LAG+"&vis="+document.visibilityState+"&q="+IQ.length+"&buf="+bufMax(),{cache:"no-store",signal:ac.signal});LAG=0;const o=await r.json();clearTimeout(to);CUR=o.c;
 if(o.v&&o.v!="__VERSION__"){location.reload();return}
 for(const e of o.m){const v=V[e.k];if(v&&v.c&&v.c.open){try{csend(v.c,e.m);NTX++}catch(x){}}}}catch(e){await new Promise(r=>setTimeout(r,1500))}}}
function ladeLib(cb){if(window.Peer)return cb();const U=["/peerjs.min.js","https://cdn.jsdelivr.net/npm/peerjs@1.5.4/dist/peerjs.min.js","https://unpkg.com/peerjs@1.5.4/dist/peerjs.min.js"];let i=0;
 const nx=()=>{if(i>=U.length)return cb();const s=document.createElement("script");s.src=U[i++];s.onload=cb;s.onerror=nx;document.head.appendChild(s)};nx()}
if(!navigator.webdriver&&!/Headless/.test(navigator.userAgent))setInterval(()=>{for(const k of [1,2,3])document.getElementById("b"+k).src="/bild?k="+k+"&t="+Date.now();fetch("/status").then(r=>r.text()).then(t=>{document.getElementById("lg").textContent=t+"\nBrücke: gesendet "+NTX+", empfangen "+NRX})},4000);
ladeLib(()=>{start();pump()});
</script></body></html>"""


class Web(http.server.BaseHTTPRequestHandler):
    Z = None
    protocol_version = "HTTP/1.1"
    # Ohne das wartet das Betriebssystem bei jeder Antwort bis zu 40 ms, bevor es den zweiten Teil (Inhalt nach den Kopfzeilen) losschickt
    # (Nagle-Verfahren + verzögerte Bestätigung) – jede Meldung ans Tablet kam dadurch bis zu 40 ms später an.
    disable_nagle_algorithm = True

    def antwort(self, code, daten, typ="text/plain; charset=utf-8"):
        if isinstance(daten, str):
            daten = daten.encode()
        self.send_response(code)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(daten)

    def do_GET(self):
        Z = self.Z
        pfad, _, q = self.path.partition("?")
        arg = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
        try:
            if pfad == "/":
                return self.antwort(200, BRUECKE.replace("__CODE__", Z.code).replace("__VERSION__", VERSION), "text/html; charset=utf-8")
            if pfad == "/out":
                Z.bruecke, Z.verb = time.monotonic(), int(arg.get("v", "0") or 0)
                Z.brueckenbericht(arg)
                ab = int(arg.get("c", "0") or 0)
                if ab > 0:
                    Z.br_cur = ab
                c, m = Z.hole(ab)
                return self.antwort(200, json.dumps({"c": c, "m": m, "v": VERSION, "s": STARTNR}), "application/json")
            if pfad == "/konf":                             # für die Brücke ohne Browser: Code und Version
                return self.antwort(200, json.dumps({"code": Z.code, "v": VERSION}), "application/json")
            if pfad == "/status":
                return self.antwort(200, status_text(Z))
            if pfad == "/bild":
                k = Z.kams[max(1, min(3, int(arg.get("k", "1")))) - 1]
                g = vorschau(k, 640 if arg.get("gross") else 400)
                if g is None:
                    return self.antwort(503, "kein Bild")
                ok, buf = cv2.imencode(".jpg", g, [cv2.IMWRITE_JPEG_QUALITY, 70])
                return self.antwort(200, buf.tobytes(), "image/jpeg")
            if pfad == "/peerjs.min.js":
                p = os.path.join(DIR, "peerjs.min.js")
                if os.path.isfile(p) and os.path.getsize(p) > 20000:
                    return self.antwort(200, open(p, "rb").read(), "application/javascript")
                return self.antwort(404, "fehlt")
            if APPDIR and pfad.startswith("/app/"):
                p = os.path.normpath(os.path.join(APPDIR, pfad[5:] or "index.html"))
                if p.startswith(os.path.normpath(APPDIR)) and os.path.isfile(p):
                    typ = "text/html; charset=utf-8" if p.endswith(".html") else "application/json" if p.endswith(".json") else "application/octet-stream"
                    return self.antwort(200, open(p, "rb").read(), typ)
            return self.antwort(404, "?")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self.antwort(500, "Fehler: %s" % e)
            except Exception:
                pass

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
            roh = self.rfile.read(n) if n > 0 else b""
            if self.path.startswith("/in"):
                if TEST_INVERZ:                            # nur für Tests: langsame Annahme nachstellen
                    time.sleep(TEST_INVERZ)
                try:
                    q = self.path.partition("?")[2]
                    m = json.loads(roh.decode("utf-8", "replace"))
                    if isinstance(m, dict) and isinstance(m.get("b"), list):   # ab 0.5: mehrere Nachrichten in einer Sendung
                        for e in m["b"]:
                            if isinstance(e, list) and len(e) == 2:
                                self.Z.empfang(e[1], int(e[0] or 0))
                    else:
                        self.Z.empfang(m, int(dict(p.split("=", 1) for p in q.split("&") if "=" in p).get("k", "1")))
                except Exception as e:
                    log("Nachricht nicht verstanden: %s" % e)
                return self.antwort(200, "ok")
            return self.antwort(404, "?")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):
        pass


def status_text(Z):
    jetzt = time.monotonic()
    z = ["Dart-Kameras neues Programm %s | %s | Code %s" % (VERSION, time.strftime("%F %T"), Z.code or "FEHLT"),
         "Brücke zum Tablet: %s | Tablet: %s" % ("läuft" if jetzt - Z.bruecke < 12 else "FEHLT",
                                                         ("verbunden (%d von 3 Kameras)" % Z.verb) if Z.verb and jetzt - Z.tablet < 8 else "nicht verbunden"),
         "Brücke: %s | längstes Stocken %d ms | wartende Nachrichten %d | Sendepuffer %d" % (
             "ohne Browser" if Z.br["vis"] == "node" else "im Browser, Seite " + str(Z.br["vis"]), Z.br["maxlag"], Z.br["q"], Z.br["buf"]),
         "Live-Bild: %s | bisher %d Bilder%s | CPU %s %%" % ("möglich" if Z.br.get("lv") else "aus (Brücke ohne Live-Bild)", Z.lvst["n"],
             (" (je %.1f ms, %.0f kB)" % (Z.lvst["ms"] / Z.lvst["n"], Z.lvst["kb"] / Z.lvst["n"])) if Z.lvst["n"] else "", Z.cpu if Z.cpu is not None else "?")]
    for k in Z.kams:
        alter = jetzt - k.zeit if k.zeit else -1
        kn = Z.kern(k.nr)
        kt = "Rechenkern FEHLT" if not kn else ("Rechenkern läuft, %s, letzte Prüfung %s ms" % ("Scheibe erkannt" if kn.cal else "sucht die Scheibe (%s)" % (kn.st or "?"), kn.ms)) if kn.lebt() else "Rechenkern startet/steht (Starts: %d)" % kn.starts
        bi = k.bel_info()
        bt = "Belichtung " + ("stellt gerade um" if bi["busy"] else "fest %.0f ms" % bi["ms"] if bi["ms"] else "fest" if bi["m"] == "fest" else "Automatik")
        z.append("Kamera %d (Zahl %s): %s | %.0f Bilder/s | %s | letztes Bild vor %s | %s" % (k.nr, Z.zahlen[k.nr - 1], k.status.upper() if k.status != "ok" else "ok", k.fps,
                                                                              bt, ("%.1f s" % alter) if alter >= 0 else "–", kt))
    try:
        te = subprocess.run(["vcgencmd", "measure_temp"], capture_output=True, text=True, timeout=2).stdout.strip().replace("temp=", "") or "?"
    except Exception:
        te = "?"
    try:
        z.append("Last %s | Temperatur %s | %s" % (open("/proc/loadavg").read().split()[0], te, wlan_text(wlan_lesen())))
    except Exception:
        pass
    with LOCK:
        z += ["", "Letzte Meldungen:"] + LOG[-8:]
    return "\n".join(z) + "\n"


def app_bereiten():
    """Die Erkennung steckt in der Dart-App (index.html). Daraus wird app.js für die Rechenkerne gezogen."""
    src, ziel = os.path.join(DIR, "index.html"), os.path.join(DIR, "app.js")
    try:
        if os.path.isfile(src) and (not os.path.isfile(ziel) or os.path.getmtime(src) > os.path.getmtime(ziel)):
            m = re.findall(r"<script>(.*?)</script>", open(src, encoding="utf-8").read(), re.S)
            if len(m) == 1 and "function findDart(" in m[0]:
                open(ziel, "w", encoding="utf-8").write(m[0])
                v = re.search(r"· Version (\d+)</span>", open(src, encoding="utf-8").read())
                log("Erkennung aus der Dart-App übernommen (Version %s)" % (v.group(1) if v else "?"))
            else:
                log("index.html enthält keine Erkennung – Rechenkerne können nicht starten")
    except Exception as e:
        log("app.js: %s" % e)


def selbsttest():
    """python3 dart-pi.py --test : jede Kamera kurz öffnen, 40 Bilder lesen, Ergebnis zeigen (Browser-Fenster müssen zu sein)."""
    pf = kamera_pfade()
    print("Gefundene USB-Kameras: %d" % len(pf))
    pf, zeilen = kamera_zuordnung(pf, speichern=False)
    for z in zeilen:
        print(z)
    for i, p in enumerate(pf, 1):
        if not p:
            continue
        k = Kamera(i, p)
        try:
            cap, info = k.oeffnen()
        except Exception as e:
            cap, info = None, str(e)
        if cap is None:
            print("Kamera %d: FEHLER %s" % (i, info))
            continue
        t0, n, f = time.monotonic(), 0, None
        for _ in range(40):
            if cap.grab():
                n += 1
        ok, f = cap.retrieve()
        dt = time.monotonic() - t0
        cap.release()
        if ok and f is not None:
            ziel = os.path.join(DIR, "test_k%d.jpg" % i)
            cv2.imwrite(ziel, f)
            print("Kamera %d: ok | %s | %d Bilder in %.1f s (%.0f/s) | Bild %dx%d Helligkeit %.0f | gespeichert %s" % (i, info, n, dt, n / max(dt, .01), f.shape[1], f.shape[0], float(np.mean(f)), ziel))
        else:
            print("Kamera %d: FEHLER kein Bild | %s" % (i, info))


def main():
    if "--test" in sys.argv:
        return selbsttest()
    code, zahlen = lies_start()
    app_bereiten()
    log("Start neues Programm %s | OpenCV %s | Code %s | Zahlen %s" % (VERSION, cv2.__version__, code or "FEHLT", zahlen))
    try:
        cv2.setNumThreads(2)
    except Exception:
        pass
    pf = [] if FAKE else kamera_pfade()
    for _ in range(30):                                    # nach dem Hochfahren kurz auf die Kameras warten
        if FAKE or len(pf) >= 3:
            break
        time.sleep(2)
        pf = kamera_pfade()
    if not FAKE:
        log("USB-Kameras gefunden: %d" % len(pf))
        pf, zeilen = kamera_zuordnung(pf)
        for z in zeilen:
            log(z)
    kams = [Kamera(i + 1, pf[i] if i < len(pf) else "") for i in range(3)]
    for k in kams:
        if FAKE or k.pfad:
            k.start()
            time.sleep(0.3)
        else:
            k.status, k.info = "fehlt", "nicht eingesteckt?"
    Web.Z = Zentrale(kams, code, zahlen)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Web)
    srv.daemon_threads = True
    log("bereit auf 127.0.0.1:%d" % PORT)
    srv.serve_forever()


if __name__ == "__main__":
    main()
