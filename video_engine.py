"""
video_engine.py — Motore di elaborazione video (FFmpeg + yt-dlp)
Nessuna dipendenza da Flet: riceve dati, esegue operazioni, comunica
il progresso tramite callback asincrone.

Importa in main.py con:  from video_engine import VideoEngine
"""

import asyncio
import os
import re
import sys
import shutil
import subprocess
import time
import json
import statistics
import bisect
from typing import Callable, Awaitable, Any, cast

from lingua import t

def get_ytdlp_path() -> str:
    """Compatibilità — usa get_tool_path internamente."""
    return get_tool_path("yt-dlp")

# Importa le utility condivise
from utils import (
    get_seconds, get_unique_filename, get_video_duration,
    safe_kill_process, kill_process_tree, ESTENSIONI_VIDEO, TEMP_MASTER_FILE,
    get_tool_path, leggi_riga_txt, righe_txt_ignorate, righe_txt_fuori_ordine, motivo_non_pronto, LOG
)

# Saturazione media (0-~180) sopra la quale un fotogramma scuro non è nero ma contenuto:
# il nero sporco dei VHS (grigio, verdastro, righe di traking) resta sotto 6, un fondo
# blu saturo arriva a 70.
SAT_NERO = 10

# Neri lunghi e suono (vedi _inizio_suono): si ascoltano i neri di almeno NERO_LUNGO secondi;
# se il suono riparte almeno ANTICIPO_SUONO secondi prima della fine del nero, il nero è
# l'apertura scura dello spot. Livelli in dB (RMS su 0.1s).
NERO_LUNGO, ANTICIPO_SUONO = 2.0, 2.0
DB_SUONO, DB_SILENZIO = -45.0, -50.0

# Coda di suono dopo uno stacco netto (vedi _coda_suono): quanto può durare al massimo, sotto
# quale durata non vale la pena spostare l'audio, e di quanti dB deve scendere per dirsi finita.
CODA_MAX, CODA_MIN, CODA_CALO = 0.45, 0.06, 20.0

# Tipo per le callback di progresso: funzione async che accetta (messaggio, colore)
LogCallback      = Callable[[str, str], Awaitable[None]]
ProgressCallback = Callable[[float, str], Awaitable[None]]  # (valore 0.0-1.0, label)


class VideoEngine:
    """
    Gestisce tutta la logica pesante: blackdetect, taglio segmenti (e master, se richiesto).
    Non sa nulla di Flet — comunica con main.py solo tramite callback.

    Uso tipico in main.py:
        engine = VideoEngine(log_cb=write_log, progress_cb=update_progress)
        await engine.process_all(queue_snapshot, state, settings)
    """

    def __init__(
        self,
        log_cb:      LogCallback,
        progress_cb: ProgressCallback,
    ):
        """
        Parametri:
            log_cb:      async def log(msg: str, color: str) — scrive nel log UI
            progress_cb: async def progress(value: float, label: str) — aggiorna la barra
        """
        self.log      = log_cb
        self.progress = progress_cb
        self._current_proc  = None
        self._running = True   # verrà sincronizzato con state["running"]
        self._prefisso_progresso = ""   # "Playlist 3/100 · " durante una playlist

        self.ytdlp_bin  = get_ytdlp_path()
        self.ffmpeg_bin = get_tool_path("ffmpeg")
        self.ffprobe_bin = get_tool_path("ffprobe")

    async def update_ytdlp(self):
        """Aggiorna il binario yt-dlp.exe direttamente usando il comando ufficiale"""
        await self.log(t("Controllo aggiornamenti per yt-dlp..."), "cyan")
        
        try:
            # Comando: yt-dlp.exe --update
            # Usiamo asyncio per non bloccare la UI
            c_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            process = await asyncio.create_subprocess_exec(
                self.ytdlp_bin, "--update",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=c_flags
            )
            self._current_proc = process
            stdout, stderr = await process.communicate()
            
            output = stdout.decode().strip()
            if "is up to date" in output:
                await self.log(t("✨ yt-dlp è già all'ultima versione disponibile."), "green")
            elif "Updated" in output:
                # Estraiamo la versione se presente, altrimenti messaggio generico
                version_match = re.search(r"stable@(\d{4}\.\d{2}\.\d{2})", output)
                v_str = t(" alla versione {v1}", v1=version_match.group(1)) if version_match else ""
                await self.log(t("✅ Aggiornamento riuscito{v_str}! Ora sei al passo con gli ultimi cambiamenti di "
                                 "YouTube.", v_str=v_str), "green")
            else:
                await self.log(t("✅ Controllo aggiornamenti completato."), "green")
                
        except Exception as e:
            await self.log(t("Impossibile aggiornare yt-dlp: {v1}", v1=str(e)), "orange")

    # ── METODO PRINCIPALE ─────────────────────────────────────────────────
    async def process_all(self, queue_snapshot: list, state: dict, settings: tuple, status_cb=None, global_progress_cb=None) -> bool:
        """
        Elabora tutti i video nella coda.
        
        Parametri:
            queue_snapshot: lista di tuple (video, txt, anno_manuale)
            state:          dizionario di stato dell'app (per leggere running/current_dir)
            settings:       tupla (crf, cusc_i, cusc_f, toll, bth, bdur)

        Ritorna True se l'elaborazione è completata, False se interrotta.
        """
        v_crf, v_cusc_i, v_cusc_f, v_toll, v_bth, v_bdur = settings
        c_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        completati = 0
        session_log = []   # raccoglie i risultati per il report finale
        dubbi_sessione = []   # [(video, [righe "clip — cosa guardare"])]: clip con stacchi senza nero
        # Nomi assegnati ma non ancora creati da FFmpeg: evita che due spot
        # con lo stesso nome (es. bumper ripetuti) si sovrascrivano nei tagli paralleli
        nomi_prenotati: set[str] = set()
        # Ripresa dopo uno Stop: i video nello storico sono già fatti e si saltano;
        # tagli_in_corso.json ricorda i clip già creati di un video lasciato a metà,
        # che vengono rimossi prima di rifarlo (niente doppioni "(2)")
        cartella_lib  = state.get("work_dir", state["current_dir"])
        storico_path  = os.path.join(cartella_lib, "storico.json")
        in_corso_path = os.path.join(cartella_lib, "tagli_in_corso.json")

        total_videos = len(queue_snapshot)

        for idx, (vid, txt, m_year) in enumerate(queue_snapshot):
            # --- AGGIORNAMENTO PROGRESSO GLOBALE (v0.86) ---
            if global_progress_cb:
                await global_progress_cb(idx, total_videos)
            # Controlla interruzione ad ogni video. Il video fermato a metà ha già il suo
            # "Interrotto": questo (idx) non è mai partito e resta com'è
            if not state["running"]:
                break

            if vid in self._leggi_json(storico_path):
                await self.log(t("⏭️ {vid}: già elaborato, saltato (per rifarlo toglilo dallo storico).", vid=vid), "grey")
                if status_cb:
                    await status_cb(idx, t("✅ Già elaborato"), "#4CAF50")
                continue

            # Un video non pronto (senza txt o con la data da confermare) non blocca gli altri:
            # si salta e resta in coda. Si decide adesso, quando tocca a lui, così vale ciò che
            # è stato sistemato mentre si tagliavano i precedenti; se la sua data o il suo txt
            # sono ancora in ricerca online li si aspetta qualche secondo.
            in_verifica, in_ricerca = state.get("date_in_verifica", ()), state.get("txt_in_ricerca", ())
            for _ in range(60):
                if (vid not in in_verifica and vid not in in_ricerca) or not state["running"]:
                    break
                await asyncio.sleep(0.5)
            vid, txt, m_year = next((q for q in state.get("queue_files", []) if q[0] == vid),
                                    (vid, txt, m_year))
            motivo = motivo_non_pronto(vid, txt, m_year, state["current_dir"], state.get("senza_data", False))
            if motivo:
                await self.log(t("⏭️ {vid}: saltato, {motivo}. Resta in coda.", vid=vid, motivo=motivo), "orange")
                if status_cb:
                    await status_cb(idx, t("⏭️ Saltato: {motivo}", motivo=motivo), "orange")
                state.setdefault("saltati", []).append((vid, motivo))
                session_log.append(t("  ⏭️ {vid} — saltato, {motivo}", vid=vid, motivo=motivo))
                continue

            # --- LOGICA DI INIZIO VIDEO ---
            t_video = time.time()   # per la stima del tempo di lavoro (vedi "tempi_video")
            # 🔵 NOTIFICA INIZIO (Diventa BLU nella lista)
            if status_cb:
                await status_cb(idx, t("⏳ In lavorazione..."), "#2196F3")

            video_path_completo = os.path.join(state["current_dir"], vid)

            from utils import leggi_data

            # leggi_data ritorna (data_GG-MM-AAAA, anno_AAAA, colore, precisione)
            # m_year può essere una data completa "GG-MM-AAAA" inserita manualmente
            data_estratta, anno_estratto, colore_data, precisione = leggi_data(vid)
            if m_year and m_year.strip() in ("", "--"):   # "--" = nessuna data scritta a mano
                m_year = None

            # Se l'utente ha inserito una data manuale, la usiamo
            # altrimenti usiamo quella estratta dal nome file
            if m_year:
                # m_year è nel formato "GG-MM-AAAA" (come lo salva DateEditorDialog)
                data_finale = m_year
                # Estrae l'anno dall'ultima parte della data manuale
                parti = m_year.split("-")
                final_year = parti[-1] if len(parti) == 3 else anno_estratto
            else:
                data_finale = data_estratta   # es. "04-12-1984"
                final_year  = anno_estratto   # es. "1984"

            # Tag per il nome file: " [04-12-1984]" o vuoto se data sconosciuta
            data_tag = f" [{data_finale}]" if data_finale else ""
            if not m_year and colore_data != "green":
                # Data non certa (si arriva qui solo con l'opzione "senza una data certa"): nel
                # nome va solo la parte che si conosce, senza giorni o mesi messi lì
                if precisione == "mese":
                    data_tag = f" [{data_finale[3:]}]"          # " [09-1987]"
                elif precisione == "anno":
                    data_tag = f" [{anno_estratto}]"           # " [1987]"
                elif not precisione:
                    data_tag, final_year = "", "Senza data"

            await self.log(t("🎬 Elaborazione: {vid}...", vid=vid), "blue")
            precedenti = self._leggi_json(in_corso_path).get(vid, [])
            if precedenti:
                rimossi = 0
                for clip in precedenti:
                    try:
                        if os.path.exists(clip):
                            os.remove(clip)
                            rimossi += 1
                    except OSError as e:
                        await self.log(t("⚠️ Impossibile rimuovere {v1}: {e}", v1=os.path.basename(clip), e=e), "orange")
                self._aggiorna_in_corso(in_corso_path, vid, None)
                await self.log(t("🧹 Ripresa dopo un'interruzione: rimossi {rimossi} clip del tentativo precedente, il "
                                 "video viene rifatto da capo.", rimossi=rimossi), "grey")
            duration = get_video_duration(video_path_completo)

            # ── 1. SORGENTE: ORIGINALE (default) O MASTER ALL-INTRA ───────
            # I clip vengono sempre ricodificati, quindi FFmpeg taglia al fotogramma
            # esatto anche dall'originale: il master aggiungerebbe solo una
            # ricodifica in più (verificato su 137 clip: stessi fotogrammi, qualità
            # più alta, file più leggeri). Resta disponibile dalle impostazioni.
            usa_master = state.get("use_master", False)
            master = master_dir = None
            if usa_master:
                # È meglio crearlo dentro la cartella dei video, non dove sta lo script
                master_dir = os.path.join(state["current_dir"], "Master_Temp")
                os.makedirs(master_dir, exist_ok=True)
                master = os.path.join(master_dir, f"MASTER_{os.path.splitext(vid)[0]}.mp4")

                # Pulizia master precedente rimasto da elaborazione interrotta
                if os.path.exists(master):
                    try:
                        os.remove(master)
                        await self.log(t("🧹 Master precedente rimosso: {v1}", v1=os.path.basename(master)), "grey")
                    except Exception as e:
                        await self.log(t("⚠️ Impossibile rimuovere master precedente: {e}", e=e), "orange")

                ok = await self._create_master(video_path_completo, master, duration, state, c_flags)
                if not ok:
                    # Se fallisce la creazione del master, segniamo l'errore (o lo Stop)
                    if not state["running"]:
                        if status_cb:
                            await status_cb(idx, t("🛑 Interrotto"), "orange")
                        break
                    if status_cb:
                        await status_cb(idx, t("❌ Errore Master"), "red")
                    continue

                if not state["running"]:
                    if status_cb:
                        await status_cb(idx, t("🛑 Interrotto"), "orange")
                    break
                sorgente = master
            else:
                await self.log(t("Taglio diretto dall'originale (senza master)."), "grey")
                sorgente = video_path_completo

            # ── 2. RICERCA NERI E CAMBI DI SCENA (un solo passaggio) ──────
            analisi = await self._analyze_video(sorgente, v_bth, v_bdur, duration, state, c_flags)
            if analisi is None:
                if status_cb:
                    await status_cb(idx, t("🛑 Interrotto"), "orange")
                break
            neri, scene, colorati = analisi

            # ── 3. LEGGI SPOT DAL TXT ─────────────────────────────────────
            # NEW: Costruiamo il percorso assoluto usando la cartella corrente
            txt_path_completo = os.path.join(state["current_dir"], txt)
            spot_list = self._read_spot_list(txt_path_completo)
            if spot_list is None:
                await self.log(t("⚠️ Impossibile leggere {txt}, salto video.", txt=txt), "orange")
                if status_cb:
                    await status_cb(idx, t("⚠️ Errore TXT"), "orange")
                continue
            await self.log(t("✅ Trovati {n_spot_list} segmenti in {txt}.", n_spot_list=len(spot_list), txt=txt), "white")
            ignorate = righe_txt_ignorate(txt_path_completo)
            if ignorate:
                await self.log(t("⚠️ Righe del txt ignorate perché non nel formato \"mm:ss - Nome\" ({n_ignorate}): "
                                 "se sono spot, restano attaccati al precedente.", n_ignorate=len(ignorate)),
                               "orange")
                for riga in ignorate[:10]:
                    await self.log(f"   · {riga}", "orange")
                if len(ignorate) > 10:
                    await self.log(t("   · ... e altre {v1}", v1=len(ignorate) - 10), "orange")
            fuori_ordine = righe_txt_fuori_ordine(txt_path_completo)
            if fuori_ordine:
                await self.log(t("⚠️ Righe del txt con l'orario uguale o precedente alla riga prima "
                                 "({n_fuori_ordine}): va bene solo se iniziano davvero nello stesso secondo, "
                                 "altrimenti correggi l'orario nel txt.", n_fuori_ordine=len(fuori_ordine)), "orange")
                for riga in fuori_ordine[:10]:
                    await self.log(f"   · {riga}", "orange")

            # ── 3b. SCEGLI IL NERO DI OGNI STACCO ─────────────────────────
            # Lo stesso nero chiude lo spot precedente (inizio nero + cuscinetto fine)
            # e apre quello successivo (fine nero - cuscinetto inizio).
            timestamps, spostamento, tagli, scarto, n_campioni = await self._scegli_tagli(
                spot_list, neri, scene, colorati, video_path_completo, duration, v_toll, c_flags)
            mmss_ = lambda t: f"{int(t) // 60:02d}:{int(t) % 60:02d}"
            if spostamento:
                await self.log(t("⚠️ Gli orari del txt arrivano a {v1} ma il video dura {v2}: sono quelli di una "
                                 "registrazione più lunga. Li uso spostati indietro di {v3} (così combaciano con i "
                                 "neri) — da verificare.", v1=mmss_(timestamps[-1] + spostamento), v2=mmss_(duration), v3=mmss_(spostamento)), "orange")
            elif timestamps and duration and timestamps[-1] >= duration:
                await self.log(t("⚠️ Gli orari del txt arrivano a {v1} ma il video dura {v2}: controlla il txt.", v1=mmss_(timestamps[-1]), v2=mmss_(duration)), "red")
            if n_campioni >= 3:
                await self.log(t("Timestamp del txt: il nero cade in media {scarto:+.2f}s dopo (misurato su "
                                 "{n_campioni} stacchi).", scarto=scarto, n_campioni=n_campioni), "grey")
            punti = []          # per ogni timestamp: (fine clip precedente, inizio clip)
            da_verificare = 0
            dubbi = {}          # indice del clip -> {"inizio"/"fine": stimato?}, per l'elenco finale
            for j, (ts, tg) in enumerate(zip(timestamps, tagli), 1):
                mmss = f"{int(ts) // 60:02d}:{int(ts) % 60:02d}"
                if tg is None:
                    punti.append((None, max(0.0, ts - v_cusc_i), 0.0))
                elif tg["tipo"] == "nero":
                    if "b_suono" in tg:
                        corr = (t(", apertura scura dello spot: si parte dal suono, non dalla fine del nero a {v1:.2f}s", v1=tg['b_suono']))
                    else:
                        corr = (t(", fine corretta da {v1:.2f}s", v1=tg['b_base']) if "b_base" in tg else "")
                    await self.log(t("Stacco {j} ({mmss}): nero {v1:.2f}-{v2:.2f}s (sensibilità {v3}{corr})", j=j, mmss=mmss, v1=tg['a'], v2=tg['b'], v3=tg['sens'], corr=corr), "grey")
                    # La fine del clip precedente resta dentro il nero: con un nero di soli
                    # 3 fotogrammi il cuscinetto arriverebbe sul primo fotogramma dello spot dopo
                    fine_prec = min(tg["a"] + v_cusc_f, tg["b"] - 0.02)
                    punti.append((fine_prec, max(0.0, tg["b"] - v_cusc_i), 0.0))
                else:
                    da_verificare += 1
                    if "bumper" in tg:
                        # punto spostato perché il bumper durava diversamente dagli altri uguali
                        motivo = (t("stacco netto dalla durata del bumper ({v1:.1f}s come gli altri)", v1=tg['bumper'])
                                  if tg["tipo"] == "scena" else
                                  t("punto calcolato dalla durata del bumper ({v1:.1f}s come gli altri)", v1=tg['bumper']))
                    else:
                        motivo = (t("stacco netto (cambio di scena)") if tg["tipo"] == "scena"
                                  else t("nessuno stacco riconoscibile, punto stimato"))
                    coda = tg.get("coda", 0.0)
                    suono = (t(" (il suono del pezzo prima continua per {coda:.2f}s: l'audio si taglia lì)", coda=coda) if coda else "")
                    await self.log(t("⚠️ Stacco {j} ({mmss}): nessun nero, {motivo} a {v1:.2f}s{suono} — da verificare", j=j, mmss=mmss, motivo=motivo, v1=tg['a'], suono=suono), "orange")
                    # lo stacco j è la fine del clip j-1 e l'inizio del clip j
                    stimato = tg["tipo"] != "scena"
                    if j >= 2:
                        dubbi.setdefault(j - 2, {})["fine"] = stimato
                    dubbi.setdefault(j - 1, {})["inizio"] = stimato
                    # Senza nero il fotogramma sul punto di stacco è già del clip successivo:
                    # mezzo fotogramma prima basta a escluderlo dal clip precedente.
                    punti.append((tg["a"] - 0.02, tg["a"], coda))

            # ── 4. CALCOLA TUTTI I JOB DI TAGLIO ─────────────────────────
            # Prima costruiamo la lista completa dei job (tempi + nomi + path)
            # senza eseguire ancora nulla. Questo ci permette di lanciare
            # più tagli in parallelo nel passo successivo.
            cut_jobs = []
            results  = []
            tagli_riusciti = 0
            for i, spot in enumerate(spot_list, 1):
                name_r = spot["n"]
                # La "/" diventa un trattino ("Promo/teaser" -> "Promo-teaser"), gli altri
                # caratteri vietati da Windows spariscono; i punti restano ("G.W. Electronics")
                name_c = re.sub(r'[\\*?:"<>|]', "", name_r.replace("/", "-"))
                if len(name_c) > 100:
                    # Troppo lungo: si taglia all'ultimo spazio (non a metà parola) e senza
                    # lasciare una parentesi aperta ("... Junior (sponsorizzato da Mo")
                    if " " in name_c[:101]:
                        name_c = name_c[:101].rsplit(" ", 1)[0]
                    else:
                        name_c = name_c[:100]
                    if name_c.count("(") > name_c.count(")"):
                        name_c = name_c[:name_c.rfind("(")]
                    name_c = name_c.rstrip(" -,")
                name_c = name_c.rstrip(". ") or "Sconosciuto"

                r_s = punti[i - 1][1]
                # Coda di suono sugli stacchi netti: l'audio di questo clip parte dopo la coda
                # del pezzo prima e finisce dopo la propria (0.02 = il mezzo fotogramma tolto)
                ritardo_audio = punti[i - 1][2]
                coda_audio = punti[i][2] + 0.02 if i < len(spot_list) and punti[i][2] else 0.0
                if i < len(spot_list):
                    r_e = punti[i][0]
                else:
                    if duration and duration > r_s:
                        r_e = duration
                    else:
                        r_e = r_s + 60

                d_cat, k, l_col = self._categorize(name_r, data_finale)
                base_libreria   = state.get("work_dir", state["current_dir"])
                target_p        = (os.path.join(base_libreria, final_year, d_cat)
                                   if d_cat
                                   else os.path.join(base_libreria, final_year))
                os.makedirs(target_p, exist_ok=True)

                nome_finale = f"{self._nome_con_canale(name_c, vid)}{data_tag}"
                out_f      = get_unique_filename(target_p, nome_finale, ext=".mkv",
                                                 reserved=nomi_prenotati)

                cut_jobs.append({
                    "idx_spot": i,
                    "r_s": r_s, "r_e": r_e,
                    "ritardo_audio": ritardo_audio, "coda_audio": coda_audio,
                    "out_f": out_f, "k": k, "l_col": l_col,
                })

            # ── 5. TAGLIA IN BATCH PARALLELI ─────────────────────────────
            # Ogni taglio ricodifica il segmento dalla sorgente (keyframe normali + CRF)
            # e scrive un file diverso: i nomi sono già stati prenotati al passo 4.
            #
            # Coda continua: appena un taglio finisce ne parte un altro, e i clip più
            # lunghi partono per primi, così alla fine i bumper corti riempiono i buchi
            # invece di lasciare core fermi ad aspettare lo spot più lungo.
            # Ogni x264 usa già tutti i core da solo: limitarne i thread non aiuta
            # (misurato su i5-13500H, da 4 a 16 tagli insieme).
            #
            # Parallelismo adattivo: metà core logici, min 1, max 12.
            # Esempi:
            #   i5-8259U (4 core /  8 thread) → 4 tagli paralleli
            #   i5-8400  (6 core /  6 thread) → 3 tagli paralleli
            #   5900X    (12 core / 24 thread) → 12 tagli paralleli
            # Il cap a 12 evita saturazione disco su HDD — su NVMe si può alzare.
            # Configurabile manualmente nelle impostazioni (0 = automatico).
            logical_cores = os.cpu_count() or 2
            # Valore manuale dalle impostazioni oppure calcolo automatico
            manual_cap = int(state.get("parallel_cuts", 0))
            if manual_cap > 0:
                parallel_cuts = manual_cap
                await self.log(
                    t("⚡ Taglio parallelo: {parallel_cuts} processi (impostazione manuale)", parallel_cuts=parallel_cuts),
                    "grey"
                )
            else:
                parallel_cuts = max(1, min(12, logical_cores // 2))
                await self.log(
                    t("⚡ Taglio parallelo: {parallel_cuts} processi ({logical_cores} core logici rilevati, "
                      "auto)", parallel_cuts=parallel_cuts, logical_cores=logical_cores),
                    "grey"
                )

            total_jobs  = len(cut_jobs)
            done_count  = 0
            # L'ETA si basa sui secondi di video già tagliati, non sul numero di clip
            sec_totali  = sum(max(0.5, j["r_e"] - j["r_s"]) for j in cut_jobs) or 1.0
            sec_fatti   = 0.0
            t_inizio    = time.time()
            coda        = sorted(cut_jobs, key=lambda j: j["r_e"] - j["r_s"], reverse=True)
            posti       = asyncio.Semaphore(parallel_cuts)
            # Processi FFmpeg attivi: Stop li chiude tutti, non solo l'ultimo
            active_procs = []

            await self.progress(0.0, t("Taglio 0/{total_jobs} ({parallel_cuts} paralleli) — calcolo ETA...", total_jobs=total_jobs, parallel_cuts=parallel_cuts))

            async def _run_one(job):
                """Esegue un singolo taglio appena si libera un posto nella coda."""
                nonlocal done_count, sec_fatti, tagli_riusciti
                async with posti:
                    if not state["running"]:
                        return
                    await self.log(
                        t("⚙️ Avvio taglio {v1}/{total_jobs}: {v2}", v1=job['idx_spot'], total_jobs=total_jobs, v2=os.path.basename(job['out_f'])),
                        "grey"
                    )
                    t_start = time.time()
                    ok = await self._cut_segment(
                        sorgente, job["r_s"], job["r_e"],
                        v_crf, job["out_f"], state, c_flags,
                        proc_list=active_procs,
                        ritardo_audio=job["ritardo_audio"], coda_audio=job["coda_audio"]
                    )
                    elapsed = round(time.time() - t_start, 1)
                    if ok:
                        # Annotato anche se lo Stop arriva ora: il clip esiste e alla
                        # ripresa va tolto prima di rifare il video
                        self._aggiorna_in_corso(in_corso_path, vid, job["out_f"])
                    if ok and state["running"]:
                        await self.log(
                            t("✅ Tagliato {v1}/{total_jobs}: {v2} ({elapsed}s)", v1=job['idx_spot'], total_jobs=total_jobs, v2=os.path.basename(job['out_f']), elapsed=elapsed),
                            job["l_col"]
                        )
                    elif not ok:
                        await self.log(
                            t("❌ Fallito {v1}/{total_jobs}: {v2}", v1=job['idx_spot'], total_jobs=total_jobs, v2=os.path.basename(job['out_f'])),
                            "red"
                        )

                done_count += 1
                sec_fatti  += max(0.5, job["r_e"] - job["r_s"])
                if ok and state["running"]:
                    tagli_riusciti += 1
                    state["stats_counts"].setdefault(job["k"], 0)
                    state["stats_counts"][job["k"]] += 1
                    if "update_stats_cb" in state and state["update_stats_cb"]:
                        await state["update_stats_cb"]()
                if state["running"]:
                    resto = (time.time() - t_inizio) / sec_fatti * (sec_totali - sec_fatti)
                    em, es = divmod(int(resto), 60)
                    await self.progress(done_count / total_jobs,
                                        t("Taglio {done_count}/{total_jobs} ({parallel_cuts} paralleli) — ~{em}m {es}s", done_count=done_count, total_jobs=total_jobs, parallel_cuts=parallel_cuts, em=em, es=es))

            await asyncio.gather(*[_run_one(j) for j in coda])
            if not state["running"]:
                await self.log(t("🛑 Interruzione durante taglio spot"), "orange")
                if status_cb:
                    await status_cb(idx, t("🛑 Interrotto"), "orange")

            # ── 5. PULIZIA E SPOSTAMENTO ──────────────────────────────────
            if master and os.path.exists(master):
                try:
                    os.remove(master)
                except Exception:
                    pass
            # Rimuove la cartella Master_Temp solo se è rimasta vuota
            if master_dir and os.path.exists(master_dir):
                try:
                    os.rmdir(master_dir)
                except Exception:
                    pass

            if state["running"]:
                # Video arrivato in fondo: i suoi clip sono definitivi
                self._aggiorna_in_corso(in_corso_path, vid, None)
                # tagli_riusciti è già accumulato batch per batch nel loop sopra, quindi qui è aggiornato con il totale reale dei tagli riusciti.

                if tagli_riusciti == 0:
                    await self.log(
                        t("⚠️ {v1} — nessun taglio riuscito, controlla i permessi della cartella di "
                          "destinazione.", v1=os.path.basename(video_path_completo)), "red"
                    )
                    if status_cb:
                        await status_cb(idx, t("❌ Nessun taglio"), "#FF3B30")
                else:
                    # Quanto ci è voluto rispetto alla durata del video: la finestra ne ricava
                    # la velocità di questo computer, per stimare il lavoro della coda
                    if duration:
                        state.setdefault("tempi_video", []).append(
                            (duration, time.time() - t_video, bool(usa_master)))
                    # Scrivi nello storico solo se almeno un taglio è riuscito
                    self._write_storico(
                        storico_path = os.path.join(
                            state.get("work_dir", state["current_dir"]), "storico.json"
                        ),
                        vid          = vid,
                        n_spot       = tagli_riusciti,
                        canale       = self._extract_channel(vid),
                        anno         = final_year,
                        clip         = [os.path.relpath(j["out_f"], state.get("work_dir", state["current_dir"]))
                                        for j in cut_jobs
                                        if os.path.exists(j["out_f"])],
                    )

                    if tagli_riusciti < len(cut_jobs):
                        await self.log(
                            t("⚠️ {v1} — {tagli_riusciti}/{n_cut_jobs} tagli riusciti.", v1=os.path.basename(video_path_completo), tagli_riusciti=tagli_riusciti, n_cut_jobs=len(cut_jobs)), "orange"
                        )
                        if status_cb:
                            await status_cb(idx, t("⚠️ {tagli_riusciti}/{n_cut_jobs} tagli", tagli_riusciti=tagli_riusciti, n_cut_jobs=len(cut_jobs)), "#FF9500")
                        session_log.append(
                            t("  ⚠️ {v1} — {tagli_riusciti}/{n_cut_jobs} tagli", v1=os.path.basename(video_path_completo), tagli_riusciti=tagli_riusciti, n_cut_jobs=len(cut_jobs))
                        )
                    elif da_verificare:
                        avviso = (t("1 stacco senza nero, da verificare") if da_verificare == 1 else
                                  t("{da_verificare} stacchi senza nero, da verificare", da_verificare=da_verificare))
                        if status_cb:
                            await status_cb(idx, f"⚠️ {avviso}", "#FF9500")
                        await self.log(
                            t("⚠️ {v1} elaborato ({tagli_riusciti} tagli) — {avviso}.", v1=os.path.basename(video_path_completo), tagli_riusciti=tagli_riusciti, avviso=avviso), "orange"
                        )
                        session_log.append(
                            t("  ⚠️ {v1} — {tagli_riusciti} tagli, {avviso}", v1=os.path.basename(video_path_completo), tagli_riusciti=tagli_riusciti, avviso=avviso)
                        )
                    else:
                        if status_cb:
                            await status_cb(idx, t("✅ Completato"), "#4CAF50")
                        await self.log(
                            t("✅ {v1} elaborato ({tagli_riusciti} tagli).", v1=os.path.basename(video_path_completo), tagli_riusciti=tagli_riusciti), "green"
                        )
                        session_log.append(
                            t("  ✅ {v1} — {tagli_riusciti} tagli", v1=os.path.basename(video_path_completo), tagli_riusciti=tagli_riusciti)
                        )
                    completati += 1
                    # dove è finito ogni clip, per ritrovarlo dall'elenco salvato su file
                    percorsi = {job["idx_spot"] - 1: os.path.relpath(job["out_f"], base_libreria)
                                for job in cut_jobs if os.path.exists(job["out_f"])}
                    righe_dubbi = self._clip_da_controllare(spot_list, dubbi, percorsi)
                    if righe_dubbi:
                        dubbi_sessione.append((vid, righe_dubbi))

        # --- AGGIORNAMENTO PROGRESSO GLOBALE (v0.86) ---
        if global_progress_cb and state.get("running", True):
            await global_progress_cb(total_videos, total_videos)

        # Report sessione nel log
        if session_log:
            await self.log("─" * 40, "grey")
            saltati = len(state.get("saltati", []))
            await self.log(t("📋 VIDEO ELABORATI IN QUESTA SESSIONE ({completati})", completati=completati)
                           + (t(", SALTATI ({saltati}, restano in coda)", saltati=saltati) if saltati else "") + ":", "cyan")
            for entry in session_log:
                await self.log(entry, "white")
            await self.log("─" * 40, "grey")

        # Gli stacchi senza nero vengono segnalati mentre si lavora, ma lì scorrono via:
        # a fine lavoro si ripetono tutti insieme, con i nomi dei due clip da guardare
        state["dubbi"] = dubbi_sessione
        if not dubbi_sessione:
            await self._salva_da_controllare(state, [], 0)
        if dubbi_sessione:
            n = sum(len(d) for _, d in dubbi_sessione)
            await self.log(t("🔎 DA CONTROLLARE: 1 clip tagliato senza un nero (il punto da guardare):")
                           if n == 1 else
                           t("🔎 DA CONTROLLARE: {n} clip tagliati senza un nero (per ognuno, il punto da "
                             "guardare):", n=n), "orange")
            for vid, righe in dubbi_sessione:
                await self.log(f"  {os.path.splitext(vid)[0]}", "white")
                for riga, stimato, _ in righe:
                    await self.log(f"     {riga}", "red" if stimato else "orange")
            await self._salva_da_controllare(state, dubbi_sessione, n)
            await self.log("─" * 40, "grey")

        return state.get("running", True)
    
    async def _salva_da_controllare(self, state, dubbi_sessione, n):
        """
        Il file "Da controllare.txt" nella libreria: l'elenco di questa elaborazione si aggiunge
        in fondo con la sua data. Prima si tolgono le righe che l'utente ha spuntato ([x]),
        così il file si accorcia da solo man mano che i clip vengono controllati.
        """
        file_elenco = os.path.join(state.get("work_dir", state["current_dir"]), "Da controllare.txt")
        try:
            testo, tolte = "", 0
            if os.path.exists(file_elenco):
                with open(file_elenco, "r", encoding="utf-8-sig", errors="replace") as f:
                    testo, tolte = self._togli_spuntati(f.read())
            elif not dubbi_sessione:
                return
            if dubbi_sessione:
                testo += f"===== Elaborazione del {time.strftime('%d-%m-%Y %H:%M')} — {n} clip da controllare =====\n"
                for vid, righe in dubbi_sessione:
                    testo += f"\n{os.path.splitext(vid)[0]}\n"
                    for riga, _, percorso in righe:
                        testo += f"  [ ] {riga}\n" + (f"        {percorso}\n" if percorso else "")
                testo += "\n"
            if testo.strip():
                with open(file_elenco, "w", encoding="utf-8-sig") as f:
                    f.write(testo)
            else:
                os.remove(file_elenco)   # tutto controllato: il file non serve più
            if tolte:
                await self.log(t("🧹 Da controllare.txt: tolto 1 clip già spuntato.") if tolte == 1 else
                               t("🧹 Da controllare.txt: tolti {tolte} clip già spuntati.", tolte=tolte), "grey")
            if dubbi_sessione:
                await self.log(t("📝 Elenco salvato anche in: {file_elenco}", file_elenco=file_elenco), "cyan")
        except OSError as e:
            await self.log(t("⚠️ Impossibile aggiornare l'elenco in {file_elenco}: {e}", file_elenco=file_elenco, e=e), "orange")

    @staticmethod
    def _togli_spuntati(testo: str) -> tuple:
        """
        Toglie da "Da controllare.txt" i clip spuntati ("[x]", con la riga del percorso sotto),
        i video rimasti senza clip e le elaborazioni rimaste senza video; aggiorna il conteggio
        nelle intestazioni. Le righe che non riconosce (appunti scritti a mano) restano.
        Ritorna (testo ripulito, quanti clip ha tolto).
        """
        sessioni, tolte = [], 0          # sessione = [intestazione, [video = [titolo, [righe]]]]
        video = None
        salta_percorso = False
        for riga in testo.splitlines():
            if riga.startswith("====="):
                sessioni.append([riga, []]); video = None; salta_percorso = False
            elif re.match(r"\s*\[\s*[xX✓✔]\s*\]", riga):
                tolte += 1; salta_percorso = True
            elif re.match(r"\s*\[\s*\]", riga):
                salta_percorso = False
                if video is None:
                    video = ["", []]
                    (sessioni or [["", []]])[-1][1].append(video) if sessioni else sessioni.append(["", [video]])
                video[1].append(riga)
            elif not riga.strip():
                salta_percorso = False
            elif riga.startswith((" ", "\t")):
                if not salta_percorso and video is not None:
                    video[1].append(riga)       # percorso del clip (o appunto rientrato) sotto la sua riga
            else:
                salta_percorso = False
                video = [riga, []]
                if not sessioni:
                    sessioni.append(["", []])
                sessioni[-1][1].append(video)
        fuori = []
        for intestazione, lista in sessioni:
            lista = [v for v in lista if any(re.match(r"\s*\[\s*\]", r) for r in v[1])]
            if not lista:
                continue
            n = sum(1 for v in lista for r in v[1] if re.match(r"\s*\[\s*\]", r))
            if intestazione:
                fuori.append(re.sub(r"— \d+ clip da controllare", f"— {n} clip da controllare", intestazione))
            for titolo, righe in lista:
                fuori.append("")
                if titolo:
                    fuori.append(titolo)
                fuori.extend(righe)
            fuori.append("")
        return ("\n".join(fuori) + "\n" if fuori else ""), tolte

    @staticmethod
    def _clip_da_controllare(spot_list, dubbi, percorsi=None) -> list:
        """
        Dai clip con un estremo tagliato senza nero, le righe per l'elenco di fine lavoro:
        [("03:05  Spot Ford Escort — inizio e fine", c'è un punto stimato?, file del clip)].
        I bumper non si elencano (contano gli spot), a meno che un loro estremo sia solo stimato.
        """
        righe = []
        for i in sorted(dubbi):
            lati = dubbi[i]
            stimato = any(lati.values())
            nome = spot_list[i]["n"]
            if nome.lower().startswith("bumper") and not stimato:
                continue
            sec = int(spot_list[i]["t"])
            nomi_lati = {"inizio": t("inizio"), "fine": t("fine")}
            cosa = t(" e ").join(nomi_lati[lato] + (t(" (punto solo stimato)") if lati[lato] else "")
                                 for lato in ("inizio", "fine") if lato in lati)
            righe.append((f"{sec // 60:02d}:{sec % 60:02d}  {nome} — {cosa}", stimato,
                          (percorsi or {}).get(i, "")))
        return righe

    @staticmethod
    def _leggi_json(path: str) -> dict:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _aggiorna_in_corso(path: str, vid: str, clip: str | None):
        """Aggiunge un clip creato al video in corso, o con clip=None chiude la sua voce."""
        dati = VideoEngine._leggi_json(path)
        if clip is None:
            if vid not in dati:
                return
            dati.pop(vid)
        else:
            dati.setdefault(vid, []).append(clip)
        try:
            if dati:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(dati, f, indent=2, ensure_ascii=False)
            elif os.path.exists(path):
                os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _write_storico(storico_path: str, vid: str, n_spot: int, canale: str, anno: str,
                       clip: list | None = None):
        """
        Aggiunge una voce al file storico.json nella Libreria Spot. "clip": i file creati, relativi
        alla libreria (dalla 1.4.3; le voci più vecchie non ce l'hanno).
        """
        try:
            storico = {}
            if os.path.exists(storico_path):
                with open(storico_path, "r", encoding="utf-8") as f:
                    storico = json.load(f)
            storico[vid] = {
                "data_elaborazione": __import__("datetime").datetime.now().strftime("%d-%m-%Y %H:%M"),
                "n_spot":  n_spot,
                "canale":  canale,
                "anno":    anno,
                "clip":    clip or [],
            }
            with open(storico_path, "w", encoding="utf-8") as f:
                json.dump(storico, f, indent=2, ensure_ascii=False)
        except Exception as e:
            pass  # Lo storico è opzionale — non blocchiamo l'elaborazione

    async def _create_master(self, vid, master, duration, state, c_flags) -> bool:
        # Assicuriamoci che la cartella di destinazione del master esista
        master_dir = os.path.dirname(master)
        if master_dir and not os.path.exists(master_dir):
            os.makedirs(master_dir, exist_ok=True)

        cmd = [get_tool_path('ffmpeg'), '-y', '-stats', '-i', vid,
               '-c:v', 'libx264', '-crf', '18', '-g', '1',
               '-c:a', 'copy', master]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=c_flags
            )
            self._current_proc = proc
            start = time.time()
            timeout = 3600
            
            last_stderr_lines = [] # Memorizziamo le ultime righe per il debug
            
            while True:
                # Controlliamo se il processo è finito
                if proc.returncode is not None:
                    break
                
                if not state["running"]:
                    await self.log(t("🛑 Interruzione durante master di {vid}", vid=vid), "orange")
                    await safe_kill_process(proc)
                    return False

                if time.time() - start > timeout:
                    await self.log(t("⏱️ Timeout creazione master per {vid}", vid=vid), "red")
                    await safe_kill_process(proc)
                    return False

                if proc.stderr is not None:
                    try:
                        # Leggiamo un chunk invece di readline()
                        # FFmpeg usa \r per sovrascrivere la riga di progresso,
                        # quindi readline() aspetta \n che non arriva mai e blocca.
                        chunk = await asyncio.wait_for(
                            proc.stderr.read(512),
                            timeout=0.5
                        )
                        if not chunk:
                            break

                        # Splittiamo su \r e \n per gestire entrambi i formati
                        text = chunk.decode(errors='ignore')
                        parts = re.split(r'[\r\n]+', text)

                        for part in parts:
                            part = part.strip()
                            if part:
                                # Memorizziamo le ultime righe per il debug in caso di errore
                                last_stderr_lines.append(part)
                                if len(last_stderr_lines) > 15:
                                    last_stderr_lines.pop(0)
                                    
                            if "time=" in part and duration > 0:
                                tm = re.search(r"time=(\d{2}:\d{2}:\d{2}.\d{2})", part)
                                if tm:
                                    current_ts = get_seconds(tm.group(1))
                                    perc = min(0.99, current_ts / duration)
                                    await self.progress(perc, t("Analisi Master: {v1}%", v1=int(perc*100)))

                    except asyncio.TimeoutError:
                        continue
                    except Exception as e:
                        await self.log(t("⚠️ Errore lettura log: {e}", e=e), "orange")
                        break
                else:
                    break

            await proc.wait()
            self._current_proc = None

            if not os.path.exists(master) or proc.returncode != 0:
                # RECUPERO ERRORE REALE
                error_msg = "\n".join(last_stderr_lines)
                await self.log(t("❌ Errore FFmpeg: {error_msg}", error_msg=error_msg), "red")
                await self.log(t("❌ Master non creato (Exit Code: {returncode})", returncode=proc.returncode), "red")
                return False

            return True

        except Exception as e:
            await self.log(t("🚨 Errore critico creazione master: {e}", e=e), "red")
            return False
        
    # ── BLACKDETECT STANDALONE (per dialog tagli manuali) ─────────────────
    async def detect_blacks_standalone(self, video_path: str, bth: str, bdur: str) -> list[float]:
        """
        Analizza un file video originale con blackdetect.
        Ritorna la lista dei black_start (inizio di ogni nero) come float.
        Usato dal dialog di taglio manuale — non richiede il master.
        """
        c_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        cmd = [get_tool_path('ffmpeg'), '-y', '-i', video_path,
               '-vf', f"blackdetect=d={bdur}:pix_th={bth}",
               '-an', '-f', 'null', '-']
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=c_flags
            )
            _, stderr_b = await proc.communicate()
            out = stderr_b.decode(errors='ignore')
            b_starts = [float(x) for x in re.findall(r"black_start:([\d.]+)", out)]
            # anche le fine, per chi le vuole (il pulsante "Usa tutti i neri" della finestra dei tagli)
            self.fine_neri = [float(x) for x in re.findall(r"black_end:([\d.]+)", out)]
            return b_starts
        except Exception as e:
            await self.log(t("⚠️ Errore blackdetect standalone: {e}", e=e), "red")
            return []

    # ── BLACKDETECT A PIÙ SENSIBILITÀ ─────────────────────────────────────
    async def _analyze_video(self, video, bth, bdur, duration, state, c_flags) -> tuple | None:
        """
        Un solo passaggio sul video (originale o master):
        - blackdetect a tre sensibilità (bth, +0.05, +0.10): il nero delle registrazioni
          VHS cambia anche dentro lo stesso video;
        - cambi di scena (scdet), per gli stacchi netti senza nero;
        - fotogrammi colorati (saturazione media > SAT_NERO): blackdetect guarda solo la
          luminosità, e un blu saturo è scuro quanto il nero sporco del VHS, che però è grigio.
        Ritorna ({sensibilità: [(black_start, black_end), ...]}, [(tempo, punteggio), ...],
        [tempi dei fotogrammi colorati]), None se interrotto.
        """
        levels = [round(float(bth) + k * 0.05, 2) for k in range(3)]
        n = len(levels)
        graph = (f"[0:v]split={n + 2}" + "".join(f"[s{i}]" for i in range(n + 2)) + ";"
                 + ";".join(f"[s{i}]blackdetect=d={bdur}:pix_th={th}[o{i}]"
                            for i, th in enumerate(levels))
                 + f";[s{n}]scale=320:-2,scdet=threshold=3[o{n}]"
                 + f";[s{n + 1}]scale=160:-2,signalstats,metadata=mode=select:"
                   f"key=lavfi.signalstats.SATAVG:value={SAT_NERO}:function=greater,"
                   f"metadata=mode=print:key=lavfi.signalstats.SATAVG[o{n + 1}]")
        maps = [a for i in range(n + 2) for a in ("-map", f"[o{i}]")]
        cmd = [get_tool_path('ffmpeg'), '-y', '-stats', '-i', video,
               '-filter_complex', graph, *maps, '-f', 'null', '-']
        # Nel grafo il filtro 0 è lo split, quindi il blackdetect i-esimo è Parsed_blackdetect_{i+1}
        names = {f"Parsed_blackdetect_{i + 1}": th for i, th in enumerate(levels)}
        found = {th: [] for th in levels}
        scene = []
        colorati = []
        rx = re.compile(r"(Parsed_blackdetect_\d+) @ [^\]]*\] black_start:\s*([\d.]+) black_end:\s*([\d.]+)")
        rx_sc = re.compile(r"lavfi\.scd\.score:\s*([\d.]+),\s*lavfi\.scd\.time:\s*([\d.]+)")
        rx_col = re.compile(r"Parsed_metadata_\d+ @ [^\]]*\] frame:\d+\s+pts:\S+\s+pts_time:([\d.]+)")

        await self.log(t("Ricerca neri (sensibilità {v1})...", v1=', '.join(map(str, levels))), "grey")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                creationflags=c_flags
            )
            self._current_proc = proc
            buf = ""
            # Nei video senza colori (bianco e nero o colori sbiaditi) nessun fotogramma passa
            # la soglia SAT_NERO: quell'uscita resta vuota e ffmpeg chiude con un errore, anche
            # se ha letto tutto il video e i risultati sono completi
            uscita_vuota = False
            while True:
                if not state["running"]:
                    await safe_kill_process(proc)
                    self._current_proc = None
                    return None
                try:
                    chunk = await asyncio.wait_for(proc.stderr.read(4096), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                if not chunk:
                    break
                buf += chunk.decode(errors="ignore")
                *lines, buf = re.split(r"[\r\n]", buf)
                for line in lines:
                    if m := rx.search(line):
                        if m.group(1) in names:
                            found[names[m.group(1)]].append((float(m.group(2)), float(m.group(3))))
                    elif m := rx_sc.search(line):
                        scene.append((float(m.group(2)), float(m.group(1))))
                    elif m := rx_col.search(line):
                        colorati.append(float(m.group(1)))
                    elif "received no packets" in line:
                        uscita_vuota = True
                    elif duration > 0 and (tm := re.search(r"time=(\d{2}:\d{2}:\d{2}\.\d{2})", line)):
                        perc = min(0.99, get_seconds(tm.group(1)) / duration)
                        await self.progress(perc, t("Ricerca neri: {v1}%", v1=int(perc * 100)))
            await proc.wait()
            self._current_proc = None
            if proc.returncode != 0 and not (uscita_vuota and not colorati):
                await self.log(t("⚠️ Ricerca neri terminata con errore (codice {returncode})", returncode=proc.returncode), "red")
            await self.log(t("Neri trovati: ") + ", ".join(
                t("{n} a sensibilità {th}", n=len(v), th=th) for th, v in found.items()), "grey")
            return found, scene, sorted(colorati)
        except Exception as e:
            self._current_proc = None
            await self.log(t("⚠️ Errore ricerca neri: {e}", e=e), "red")
            return {th: [] for th in levels}, [], None

    async def _scegli_tagli(self, spot_list, neri, scene, colorati, video, durata, toll, c_flags) -> tuple:
        """
        Tutta la scelta dei punti di taglio di un video, dai risultati dell'analisi: orari del
        txt riallineati se serve, nero (o stacco netto) di ogni stacco, neri lunghi col suono.
        La usa anche la prova anti-regressione (tools/regressione.py): ogni passo nuovo va qui.
        Ritorna (timestamps usati, spostamento degli orari, tagli, scarto, n_campioni).
        """
        timestamps = [s["t"] for s in spot_list]
        timestamps, spostamento = self._allinea_timestamps(timestamps, neri, durata, toll)
        tagli, scarto, n_campioni = self._choose_cuts(timestamps, neri, scene, toll, colorati)
        await self._applica_suono(tagli, video, c_flags)
        self._correggi_bumper(spot_list, tagli, scene)
        await self._applica_code(tagli, video, c_flags)
        return timestamps, spostamento, tagli, scarto, n_campioni

    @staticmethod
    def _correggi_bumper(spot_list, tagli, scene):
        """
        I bumper di un video sono sempre gli stessi, ripetuti: se lo stesso nome compare almeno
        3 volte e quasi sempre dura uguale, quella è la sua durata. Un bumper che esce molto
        più lungo o più corto ha un estremo sbagliato (di solito uno stacco debole non visto,
        bumper scuro verso spot scuro): si sposta l'estremo meno sicuro alla distanza giusta
        dall'altro, agganciandolo allo stacco più vicino a quel punto, anche se debole.
        Un estremo su un nero non si tocca mai. Il taglio spostato ha "bumper": durata usata.
        """
        TOLL_DURATA, AGGANCIO, STACCO_DEBOLE, MIN_VOLTE = 0.5, 0.3, 2.0, 3
        n = len(tagli)

        def forza(t):
            if t["tipo"] == "nero":
                return float("inf")
            if t["tipo"] == "stima":
                return 0.0
            return max((p for x, p in scene if abs(x - t["a"]) < 0.021), default=0.0)

        gruppi = {}
        for k, s in enumerate(spot_list):
            nome = s["n"].strip().lower()
            if nome.startswith("bumper") and k + 1 < n and tagli[k] and tagli[k + 1]:
                gruppi.setdefault(nome, []).append(k)

        for volte in gruppi.values():
            if len(volte) < MIN_VOLTE:
                continue
            durate = {k: tagli[k + 1]["a"] - tagli[k]["b"] for k in volte}
            buone = [d for k, d in durate.items()
                     if tagli[k]["tipo"] != "stima" and tagli[k + 1]["tipo"] != "stima"]
            if len(buone) < MIN_VOLTE:
                continue
            tipica = statistics.median(buone)
            if sum(1 for d in buone if abs(d - tipica) <= 0.3) * 2 < len(buone):
                continue   # durate troppo diverse tra loro: non c'è una durata da imparare
            for k in volte:
                if abs(durate[k] - tipica) <= TOLL_DURATA:
                    continue
                inizio, fine = tagli[k], tagli[k + 1]
                # Il txt stesso dice se questo bumper è più lungo degli altri (es. doppia sigla,
                # "00:31" e poi "00:36"): gli orari sono al secondo, quindi fino a 1.5s di
                # differenza non dicono nulla. Se però la riga ha l'orario doppio (errore del
                # txt) e l'inizio è solo stimato, il txt lì non conta.
                passo_txt = spot_list[k + 1]["t"] - spot_list[k]["t"]
                txt_sbagliato = (k > 0 and spot_list[k]["t"] <= spot_list[k - 1]["t"]
                                 and inizio["tipo"] == "stima")
                if abs(passo_txt - tipica) > 1.5 and not txt_sbagliato:
                    continue

                def prova(sposta_fine):
                    """(agganciato a uno stacco vero, punto, taglio da spostare), None se non ci sta."""
                    if sposta_fine:   # fine del bumper = inizio del pezzo dopo
                        quale, punto, lo = k + 1, inizio["b"] + tipica, inizio["b"]
                        hi = min((t["a"] for t in tagli[k + 2:] if t), default=float("inf"))
                    else:             # inizio del bumper = fine del pezzo prima
                        quale, punto, hi = k, fine["a"] - tipica, fine["a"]
                        lo = max((t["b"] for t in tagli[:k] if t), default=0.0)
                    if not lo < punto < hi:
                        return None
                    vicini = [(p, x) for x, p in scene
                              if abs(x - punto) <= AGGANCIO and p >= STACCO_DEBOLE and lo < x < hi]
                    return (True, max(vicini)[1], quale) if vicini else (False, punto, quale)

                tipi = (inizio["tipo"], fine["tipo"])
                scelta = None
                if tipi == ("nero", "nero") or tipi == ("stima", "stima"):
                    continue   # tra due neri è davvero diverso; tra due stime non c'è appiglio
                if tipi[0] == "nero":
                    # Il bumper parte esattamente dove finisce il nero: la fine si può calcolare
                    scelta = prova(True)
                elif tipi[1] == "nero":
                    # Prima di un nero può esserci una dissolvenza che allunga il bumper:
                    # l'inizio si sposta solo su uno stacco vero, o se era soltanto stimato
                    r = prova(False)
                    if r and (r[0] or tipi[0] == "stima"):
                        scelta = r
                elif "stima" in tipi:
                    scelta = prova(tipi[1] == "stima")   # si sposta l'estremo stimato
                else:
                    # Due stacchi veri: uno si sposta solo su un altro stacco vero, e resta
                    # fermo il più forte dei due
                    validi = [(forza(fermo), r) for fermo, r in ((inizio, prova(True)), (fine, prova(False)))
                              if r and r[0]]
                    if validi:
                        scelta = max(validi, key=lambda v: v[0])[1]
                if not scelta:
                    continue
                agganciato, punto, quale = scelta
                tagli[quale] = {"tipo": "scena" if agganciato else "stima", "a": punto, "b": punto,
                                "bumper": tipica}

    @staticmethod
    def _allinea_timestamps(timestamps: list, neri: dict, durata: float, toll: float) -> tuple:
        """
        Alcune descrizioni hanno gli orari di una registrazione più lunga ("03:57 ... 07:43"
        per un video di 4 minuti e mezzo). Se gli orari escono dal video ma, facendoli partire
        da zero, ci stanno e combaciano con i neri (almeno metà degli stacchi, e più di prima),
        si usano spostati. Ritorna (timestamps, spostamento applicato in secondi).
        """
        if len(timestamps) < 2 or not durata or timestamps[0] <= 0 or timestamps[-1] < durata:
            return timestamps, 0.0
        t0 = timestamps[0]
        if timestamps[-1] - t0 >= durata or not neri:
            return timestamps, 0.0
        base = neri[min(neri)]

        def vicini(ts):
            return sum(1 for t in ts[1:] if any(a - toll <= t <= b + toll for a, b in base))

        spostati = [t - t0 for t in timestamps]
        if vicini(spostati) >= max(1, (len(timestamps) - 1) // 2) and vicini(spostati) > vicini(timestamps):
            return spostati, t0
        return timestamps, 0.0

    @staticmethod
    def _choose_cuts(timestamps: list, neri: dict, scene: list, toll: float,
                     colorati: list | None = None) -> tuple:
        """
        Trova il punto di taglio di ogni stacco (uno per timestamp del txt).

        1. I pezzi di nero separati da meno di 0.2s diventano un nero unico
           (disturbi VHS in mezzo al nero).
        2. Scarto: i timestamp di uno stesso video hanno di solito un anticipo costante
           (mdeplo: ~+0.8s), misurato sugli stacchi con un solo nero corto vicino.
           Il punto atteso di ogni stacco è timestamp + scarto.
        3. Alla sensibilità più severa gli stacchi si assegnano tutti insieme: un nero va
           bene se dista al massimo toll dal punto atteso (0 se il punto cade dentro il nero,
           così funzionano anche i neri lunghi), in ordine e senza mai riusare lo stesso nero.
           Un timestamp uguale al precedente non dice nulla: prende il primo nero libero,
           purché non sia più di toll prima del suo orario.
        4. Stacchi rimasti senza nero: sensibilità più permissive, poi il cambio di scena
           (stacco netto) abbastanza forte più vicino al punto atteso, infine il punto atteso
           stesso. Per uno stacco netto il punto atteso usa l'anticipo misurato sull'inizio dei
           neri, non sulla fine: il txt segna l'inizio del nero e su uno stacco netto non c'è
           nero da attraversare (con i bumper di 2s si prendeva lo stacco dopo).
        5. La fine di ogni nero si allunga con le sensibilità più permissive (nero VHS che
           schiarisce), fermandosi al primo fotogramma colorato (vedi colorati).

        Ritorna (tagli, scarto, n_campioni). tagli[k] è None (primo spot senza nero) oppure
        {"tipo": "nero"|"scena"|"stima", "a": inizio, "b": fine, "sens": sensibilità del nero};
        "b_base" è la fine del nero prima del passo 5, se è cambiata.
        """
        GAP, MAX_CORTO, PENALITA, SCENA_MIN = 0.2, 1.5, toll + 0.5, 5.0
        levels = sorted(neri)

        def unisci(lst):
            out = []
            for a, b in sorted(lst):
                if out and a - out[-1][1] <= GAP + 1e-6:
                    out[-1] = (out[-1][0], max(out[-1][1], b))
                else:
                    out.append((a, b))
            return out

        def distanza(p, b):
            return 0.0 if b[0] <= p <= b[1] else min(abs(p - b[0]), abs(p - b[1]))

        neri = {th: unisci(v) for th, v in neri.items()}
        base = neri[levels[0]]

        campioni, campioni_inizio = [], []
        for t in timestamps:
            c = [b for b in base if abs(b[1] - t) <= toll]
            if len(c) == 1 and c[0][1] - c[0][0] <= MAX_CORTO:
                campioni.append(c[0][1] - t)
                campioni_inizio.append(c[0][0] - t)
        scarto = statistics.median(campioni) if len(campioni) >= 3 else 0.0
        attesi = [t + scarto for t in timestamps]
        # Punto atteso di uno stacco netto (senza nero): dove il nero inizierebbe
        scarto_inizio = statistics.median(campioni_inizio) if len(campioni_inizio) >= 3 else 0.0
        attesi_netti = [t + scarto_inizio for t in timestamps]
        n = len(attesi)

        # 3. Programmazione dinamica: stato = indice dell'ultimo nero usato
        stati = {-1: (0.0, [])}
        for k, p in enumerate(attesi):
            duplicato = k > 0 and timestamps[k] <= timestamps[k - 1]
            limite = attesi[k + 1] if k + 1 < n else float("inf")
            nuovi = {}
            for ultimo, (costo, scelte) in stati.items():
                opzioni = [(ultimo, costo + PENALITA, None)]
                for j in range(ultimo + 1, len(base)):
                    b = base[j]
                    if duplicato:
                        if b[0] > limite:
                            break
                        # Solo un nero vicino al suo orario: se nel txt l'orario doppio è
                        # un errore, il primo nero libero può essere minuti prima e
                        # schiaccerebbe lì tutti gli stacchi in mezzo
                        if b[1] >= p - toll:
                            opzioni.append((j, costo + 0.001 * (j - ultimo), j))
                    else:
                        if b[0] > p + toll:
                            break
                        d = distanza(p, b)
                        if d <= toll:
                            opzioni.append((j, costo + d, j))
                for chiave, c, scelta in opzioni:
                    if chiave not in nuovi or c < nuovi[chiave][0]:
                        nuovi[chiave] = (c, scelte + [scelta])
            stati = nuovi
        scelte = min(stati.values(), key=lambda s: s[0])[1]

        tagli = [{"tipo": "nero", "a": base[j][0], "b": base[j][1], "sens": levels[0]}
                 if j is not None else None for j in scelte]

        # 4. Stacchi senza nero, sempre tra i due stacchi vicini
        for k in range(n):
            if tagli[k]:
                continue
            p = attesi[k]
            lo = max((t["b"] for t in tagli[:k] if t), default=0.0)
            hi = min((t["a"] for t in tagli[k + 1:] if t), default=float("inf"))
            for th in levels[1:]:
                c = [b for b in neri[th] if b[0] >= lo and b[1] <= hi and distanza(p, b) <= toll]
                if c:
                    b = min(c, key=lambda x: distanza(p, x))
                    tagli[k] = {"tipo": "nero", "a": b[0], "b": b[1], "sens": th}
                    break
            if not tagli[k] and k > 0:   # il primo spot senza nero parte dal suo timestamp
                p = attesi_netti[k]
                c = [s for s in scene if lo < s[0] < hi and abs(s[0] - p) <= toll and s[1] >= SCENA_MIN]
                if c:
                    # Il più vicino, non il più forte: negli spot molto montati uno stacco
                    # interno può essere più netto di quello vero
                    s = min(c, key=lambda x: abs(x[0] - p))
                    tagli[k] = {"tipo": "scena", "a": s[0], "b": s[0]}
                else:
                    q = min(max(p, lo), hi)
                    tagli[k] = {"tipo": "stima", "a": q, "b": q}

        # 5. Fine del nero: sui nastri rovinati il nero si "solleva" verso il grigio (o un
        #    disturbo lo spezza) e la sensibilità scelta ne vede solo la prima parte. Se alle
        #    sensibilità più permissive lo stesso nero continua, il clip successivo parte dalla
        #    fine vera, mai oltre l'inizio dello stacco dopo. Il nero finisce comunque al primo
        #    fotogramma colorato: per la luminosità un blu saturo è "nero", ma è già lo spot.
        #    Senza i dati sul colore (analisi fallita) i neri restano come sono.
        #    La fine del clip precedente non cambia.
        if colorati is not None:
            for k, tg in enumerate(tagli):
                if not tg or tg["tipo"] != "nero":
                    continue
                hi = min((t["a"] for t in tagli[k + 1:] if t), default=float("inf"))
                fine = tg["b"]
                for th in levels:
                    if th <= tg["sens"]:
                        continue
                    for x, y in neri[th]:
                        if x <= fine + GAP + 1e-6 and fine < y < hi:
                            fine = y
                # Un nero scelto a sensibilità permissiva può contenere colore già dall'inizio
                da = tg["a"] if tg["sens"] > levels[0] else tg["b"]
                i = bisect.bisect_left(colorati, da - 1e-3)
                if i < len(colorati) and colorati[i] < fine:
                    fine = max(colorati[i], tg["a"])
                if fine <= tg["a"] + 1e-6:
                    # Colorato fin dal primo fotogramma: non era un nero ma lo sfondo scuro
                    # dello spot successivo, quindi è uno stacco netto proprio lì
                    tagli[k] = {"tipo": "scena", "a": tg["a"], "b": tg["a"], "b_base": tg["b"]}
                elif abs(fine - tg["b"]) > 1e-6:
                    tg["b_base"], tg["b"] = tg["b"], fine
        return tagli, scarto, len(campioni)

    # ── LETTURA TXT ───────────────────────────────────────────────────────
    def _read_spot_list(self, txt_path) -> list | None:
        """
        Legge il file .txt degli spot e ritorna lista di dict {t, n}.
        Ritorna None se il file non è leggibile.
        """
        try:
            spot_list = []
            with open(txt_path, 'r', encoding='utf-8') as f:
                for line in f:
                    if riga := leggi_riga_txt(line):
                        spot_list.append({
                            "t": get_seconds(riga[0]),
                            "n": riga[1]
                        })
            return spot_list
        except Exception:
            return None

    async def _applica_suono(self, tagli, video, c_flags):
        """
        Un nero lungo può essere l'apertura scura dello spot successivo (Super Faust: 8s di
        buio col sonoro, poi compare la bomboletta): se dopo un silenzio il suono riparte ben
        prima che torni l'immagine, il clip parte da lì ("b_suono" = fine del nero originale).
        Le pause vere restano in silenzio fino alla fine del nero e non cambiano.
        """
        for tg in tagli:
            if tg and tg["tipo"] == "nero" and tg["b"] - tg["a"] >= NERO_LUNGO:
                livelli = await self._livelli_audio(video, tg["a"], tg["b"], c_flags)
                inizio = self._inizio_suono(livelli)
                if inizio is not None and inizio <= tg["b"] - ANTICIPO_SUONO:
                    tg["b_suono"], tg["b"] = tg["b"], inizio

    async def _applica_code(self, tagli, video, c_flags):
        """
        Stacchi netti senza nero: nelle registrazioni dell'83-84 il suono del pezzo prima dura
        spesso qualche fotogramma più dell'immagine (l'ultima nota del jingle del bumper finiva
        all'inizio dello spot dopo). Se dopo lo stacco il suono continua e poi tace, l'audio
        si taglia lì ("coda" = secondi dopo lo stacco); l'immagine resta tagliata sullo stacco.
        """
        for tg in tagli:
            if tg and tg["tipo"] == "scena":
                livelli = await self._livelli_audio(video, max(0.0, tg["a"] - 0.12),
                                                    tg["a"] + CODA_MAX + 0.12, c_flags, passo=0.02)
                coda = self._coda_suono(livelli, tg["a"])
                if coda:
                    tg["coda"] = coda

    @staticmethod
    def _coda_suono(livelli, a) -> float | None:
        """
        Secondi di suono dopo lo stacco a, prima di un silenzio netto (0.1s almeno CODA_CALO dB
        sotto il suono di prima dello stacco). None se prima dello stacco c'è già silenzio, se
        il suono tace subito o se non tace entro CODA_MAX (è già il sonoro del pezzo dopo).
        """
        prima = [db for t, db in livelli if a - 0.12 <= t < a]
        dopo = [(t - a, db) for t, db in livelli if t >= a]
        if not prima or max(prima) < -40:
            return None
        soglia = min(DB_SUONO, max(prima) - CODA_CALO)
        for i, (t, _) in enumerate(dopo):
            if t > CODA_MAX or i + 5 > len(dopo):
                return None
            if all(db < soglia for _, db in dopo[i:i + 5]):
                return round(t, 2) if t >= CODA_MIN else None
        return None

    async def _livelli_audio(self, video, a, b, c_flags, passo=0.1) -> list:
        """Livello dell'audio (dB RMS) ogni passo secondi tra a e b: [(tempo, dB)]; [] se non si legge."""
        cmd = [get_tool_path('ffmpeg'), '-v', 'error', '-ss', f"{a:.2f}", '-i', video,
               '-t', f"{b - a:.2f}", '-vn', '-af',
               f"aresample=44100,asetnsamples=n={round(44100 * passo)},astats=metadata=1:reset=1,"
               "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-", '-f', 'null', '-']
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                creationflags=c_flags)
            out, _ = await asyncio.wait_for(proc.communicate(), 60)
        except (OSError, asyncio.TimeoutError):
            return []
        livelli, t = [], None
        for riga in out.decode(errors="ignore").splitlines():
            if "pts_time:" in riga:
                t = a + float(riga.split("pts_time:")[1])
            elif "RMS_level=" in riga and t is not None:
                v = riga.split("=")[1]
                livelli.append((t, -120.0 if "inf" in v else float(v)))
        return livelli

    @staticmethod
    def _inizio_suono(livelli) -> float | None:
        """
        Dentro un nero: inizio dell'ultimo tratto di suono che arriva fino alla fine del nero,
        se prima c'è un silenzio. None se il nero è muto in fondo, se il suono c'è per tutto
        il nero (nessuno stacco sentito) o se l'audio non si legge.
        """
        i = len(livelli)
        while i > 0 and livelli[i - 1][1] > DB_SUONO:
            i -= 1
        if i == len(livelli) or i == 0 or not any(db < DB_SILENZIO for _, db in livelli[:i]):
            return None
        return livelli[i][0]

    @staticmethod
    async def _scarta_parziale(out_f):
        """Cancella il clip rimasto a metà (Stop, timeout o errore): in libreria solo clip completi."""
        for _ in range(10):
            try:
                if os.path.exists(out_f):
                    os.remove(out_f)
                return
            except PermissionError:
                # Windows può tenere il file aperto per un attimo dopo la chiusura di FFmpeg
                await asyncio.sleep(0.2)
            except OSError:
                return

    async def _cut_segment(self, src, r_s, r_e, crf, out_f, state, c_flags,
                           proc_list: list | None = None,
                           ritardo_audio: float = 0.0, coda_audio: float = 0.0) -> bool:
        """
        Taglia un singolo segmento dalla sorgente (originale o master) e lo salva in out_f.
        proc_list: lista condivisa dove registrare il processo attivo,
                   usata dai tagli paralleli per killarli tutti su Stop.
        ritardo_audio: l'audio parte tanti secondi dopo l'immagine (all'inizio c'è ancora
                   la coda sonora del pezzo prima, che resta a lui).
        coda_audio: l'audio prosegue tanti secondi oltre la fine, con l'ultimo fotogramma fermo.
        Ritorna True se riuscito.
        """
        # Seek ibrido: salto veloce fino a 1s prima, poi seek preciso sull'ultimo secondo.
        # Dall'originale FFmpeg riparte dal keyframe precedente e decodifica fino al
        # fotogramma esatto, quindi il primo fotogramma è lo stesso che dal master.
        # Stesso risultato del solo seek dopo -i (anche nei pacchetti audio copiati),
        # ma senza decodificare il video dall'inizio.
        pre = min(1.0, r_s)
        durata = max(0.5, r_e - r_s)
        cmd = [get_tool_path('ffmpeg'), '-y', '-ss', f"{r_s - pre:.2f}", '-i', src]
        if ritardo_audio:
            # L'audio si legge da un secondo ingresso che parte più avanti; i pacchetti copiati
            # si rimettono poi al loro posto nel tempo (setts), così resta in sincrono
            # (-t sull'ingresso: quello in uscita conta i tempi prima dello spostamento e
            # lascerebbe passare l'inizio del pezzo dopo)
            cmd += ['-ss', f"{r_s - pre + ritardo_audio:.2f}",
                    '-t', f"{pre + durata + coda_audio - ritardo_audio:.2f}", '-i', src,
                    '-map', '0:v:0', '-map', '1:a:0?']
        cmd += ['-ss', f"{pre:.2f}", '-t', f"{durata + coda_audio:.2f}"]
        if coda_audio:
            cmd += ['-vf', f"trim=end={pre + durata:.2f},"
                           f"tpad=stop_mode=clone:stop_duration={coda_audio:.2f}"]
        cmd += ['-c:v', 'libx264', '-crf', str(crf), '-g', '50', '-c:a', 'copy']
        if ritardo_audio:
            cmd += ['-bsf:a', f"setts=pts=PTS+{ritardo_audio:.2f}/TB:dts=DTS+{ritardo_audio:.2f}/TB"]
        cmd.append(out_f)
        LOG.debug("taglio: %s", " ".join(cmd))
        # Quello che ffmpeg scrive va in un file temporaneo: il comando resta identico, ma se il
        # taglio fallisce si può leggere il perché (prima si sapeva solo il codice d'uscita)
        import tempfile
        uscita_ff = tempfile.TemporaryFile()
        try:
            p_cut = await asyncio.create_subprocess_exec(*cmd, stderr=uscita_ff, creationflags=c_flags)
            # Registra il processo nella lista condivisa del batch (thread-safe per asyncio)
            if proc_list is not None:
                proc_list.append(p_cut)
            else:
                self._current_proc = p_cut

            timeout    = 3600
            start_time = time.time()

            while p_cut.returncode is None:
                if not state.get("running", True):
                    await self.log(t("🛑 Interruzione forzata FFmpeg..."), "orange")
                    await safe_kill_process(p_cut)
                    await self._scarta_parziale(out_f)
                    return False
                await asyncio.sleep(0.1)
                if time.time() - start_time > timeout:
                    await self.log(t("⏱️ Timeout FFmpeg..."), "red")
                    await safe_kill_process(p_cut)
                    await self._scarta_parziale(out_f)
                    return False

            await p_cut.wait()
            if proc_list is not None and p_cut in proc_list:
                proc_list.remove(p_cut)
            else:
                self._current_proc = None

            if p_cut.returncode != 0:
                uscita_ff.seek(0)
                righe = [r.strip() for r in uscita_ff.read().decode("utf-8", errors="replace").splitlines()
                         if r.strip() and not r.lstrip().startswith(("frame=", "size="))]
                LOG.error("ffmpeg, taglio non riuscito (codice %s) per %s:\n%s", p_cut.returncode,
                          out_f, "\n".join(righe[-25:]))
                motivo = f" — {righe[-1][:160]}" if righe else ""
                await self.log(
                    t("⚠️ FFmpeg errore (code {returncode}): {v1}{motivo}", returncode=p_cut.returncode, v1=os.path.basename(out_f), motivo=motivo),
                    "red"
                )
                await self._scarta_parziale(out_f)
                return False
            return True
        except Exception as e:
            await self.log(t("🚨 Errore critico FFmpeg: {e}", e=e), "red")
            await self._scarta_parziale(out_f)
            if proc_list is None:
                self._current_proc = None
            return False
        finally:
            uscita_ff.close()
        
    # ── RILEVAMENTO CANALE ────────────────────────────────────────────────
    CANALI = [
        # RAI
        (["raiuno", "rai uno", "rai 1", "rai1"],          "Rai 1"),
        (["raidue", "rai due", "rai 2", "rai2"],          "Rai 2"),
        (["raitre", "rai tre", "rai 3", "rai3"],          "Rai 3"),
        # Mediaset
        (["canale 5", "canale5"],                          "Canale 5"),
        (["retequattro", "rete 4", "rete4", "rete quattro"], "Rete 4"),
        (["italia 1", "italia1"],                          "Italia 1"),
        # Locali e altri
        (["antenna 3", "antenna3"],                        "Antenna 3"),
        (["tmc", "telemontecarlo"],                        "TMC"),
        (["odeon"],                                        "Odeon"),
        (["tva", "televisione delle alpi"],                "TVA"),
        (["fininvest"],                                    "Fininvest"),
        (["europ2", "europa 2"],                           "Europa 2"),
        (["videomusic"],                                   "VideoMusic"),
        (["italia 7", "italia7"],                          "Italia 7"),
        (["tele+", "tele +", "telepiù", "sky"],           "Tele+"),
    ]

    @staticmethod
    def _extract_channel(name_r: str) -> str:
        """
        Cerca il nome del canale nel titolo del file.
        Ritorna il nome canale formattato oppure "" se non trovato.
        """
        n = name_r.lower()
        for keywords, label in VideoEngine.CANALI:
            if any(k in n for k in keywords):
                return label
        return ""

    @staticmethod
    def _nome_con_canale(nome: str, vid: str) -> str:
        """
        Nome del clip con il canale del video, scritto una volta sola nella forma standard.
        Il canale che mdeplo mette in coda al nome ("Promo X - Retequattro", anche seguito
        da "(sponsorizzato da ...)") diventa la forma standard ("Promo X - Rete 4").
        Se il nome cita già il canale in un altro punto ("Bumper ident Retequattro") resta
        com'è; se non lo cita, il canale viene aggiunto in coda.
        """
        label = VideoEngine._extract_channel(vid)
        if not label:
            return nome
        alias = next(k for k, lb in VideoEngine.CANALI if lb == label)
        parti = nome.split(" - ")
        for i, parte in enumerate(parti[1:], 1):
            for a in alias:
                if m := re.match(rf"{re.escape(a)}(?=\s*(\(|$))", parte, re.IGNORECASE):
                    parti[i] = label + parte[m.end():]
                    break
        nome = " - ".join(parti)
        if any(a in nome.lower() for a in alias):
            return nome
        return f"{nome} - {label}"

    # ── CATEGORIZZAZIONE SPOT ─────────────────────────────────────────────
    # Parole inglesi, per i txt scritti altrove: valgono solo per i nomi che le regole italiane
    # sopra lasciano tra gli spot generici. Prima la parola che apre il nome, poi le altre.
    _PRIME_INGLESI = [
        (("advert", "advertisement", "ad", "ads", "commercial", "commercials"), ("", "spot", "#2ECC71")),
        (("teaser", "preview", "promos"), ("Promo", "promo", "#F1C40F")),
        (("ident", "idents", "sting", "bumpers"), ("Bumper", "bumper", "#00E5FF")),
        (("continuity", "announcement", "announcements", "announcer"), ("Annunci", "annunci", "#FF85FF")),
        (("caption", "slide", "testcard", "clock"), ("Cartelli", "cartelli", "#E0E0E0")),
        (("titles", "opening", "intro", "outro"), ("Videosigle", "videosigle", "#BF94FF")),
        (("news", "newsflash", "bulletin", "weather"), ("Telegiornali", "telegiornali", "#FFAB40")),
    ]
    _PAROLE_INGLESI = [
        (r"\b(christmas|xmas|new year|festive|season'?s greetings|happy holidays)\b", ("Natale", "natale", "#FF3D00")),
        (r"\b(continuity|announcement|schedule|line-?up)\b", ("Annunci", "annunci", "#FF85FF")),
        (r"\b(coming up|coming soon|next on|tonight on|later on)\b", ("Promo", "promo", "#F1C40F")),
        (r"\b(ident|break bumper|end of part|start of part)\b", ("Bumper", "bumper", "#00E5FF")),
        (r"\b(test card|testcard|caption|slide|clock)\b", ("Cartelli", "cartelli", "#E0E0E0")),
        (r"\b(opening titles|title sequence|closing titles|end credits)\b", ("Videosigle", "videosigle", "#BF94FF")),
        (r"\b(news|newsflash|bulletin|weather forecast)\b", ("Telegiornali", "telegiornali", "#FFAB40")),
    ]

    @staticmethod
    def _categorize(name_r: str, data: str | None = None) -> tuple:
        """
        Ritorna (cartella_destinazione, chiave_stats, colore_log)
        data: "GG-MM-AAAA" del video (o None), serve per i marchi natalizi.
        """
        n = name_r.lower()

        # --- CATEGORIA FESTIVITÀ (Natale & Capodanno) ---
        # Usiamo radici per catturare singolari/plurali e varianti
        keywords_feste = [
            # Natale: Dolci
            "nataliz", "natale", "pandor", "panetton",

            # Capodanno e Festeggiamenti
            "capodanno", "vigilia", "brindisi", "spumant",
            "cenon", "cin cin", "buon anno",

            # Termini generici ma sicuri
            "augur", "buone feste", "festività"
        ]
        # Marchi dei dolci natalizi: fanno anche caramelle e gelati ("Sanagola Alemagna",
        # "Tartufone Motta"), quindi valgono solo per i video di novembre, dicembre e gennaio
        # (o senza data)
        marchi_feste = ["bauli", "melegatti", "alemagna", "maina", "paluani", "tartufon"]
        try:
            periodo_feste = int(data.split("-")[1]) in (11, 12, 1)
        except (AttributeError, IndexError, ValueError):
            periodo_feste = True

        if any(x in n for x in keywords_feste) or (periodo_feste and any(x in n for x in marchi_feste)):
            return "Natale", "natale", "#FF3D00"
        # ---------------------------------

        # Nei txt la prima parola dice il tipo ("Spot ...", "Promo/anticipazioni ..."): vale
        # quella, così "Spot promozioni Fiat" non finisce nei Promo né "Spot giornale annunci"
        # negli Annunci. Le parole chiave sotto restano per i nomi che iniziano diversamente.
        prima = re.split(r"[\s/]+", n.strip(' "'), maxsplit=1)[0]
        if prima in ("spot", "minispot"):
            return "", "spot", "#2ECC71"
        if prima in ("promo", "trailer"):
            return "Promo", "promo", "#F1C40F"
        if prima == "bumper":
            return "Bumper", "bumper", "#00E5FF"
        if prima in ("annuncio", "annunci"):
            return "Annunci", "annunci", "#FF85FF"
        if prima in ("cartello", "cartelli"):
            return "Cartelli", "cartelli", "#E0E0E0"
        if prima in ("videosigla", "videosigle", "sigla", "sigle"):
            return "Videosigle", "videosigle", "#BF94FF"

        if "annunc"     in n: return "Annunci",     "annunci",      "#FF85FF"
        if any(x in n for x in ["promo", "trailer"]): 
            return "Promo", "promo", "#F1C40F"
        if "bumper"     in n: return "Bumper",      "bumper",       "#00E5FF"
        if "cartell"    in n: return "Cartelli",    "cartelli",     "#E0E0E0"
        if "videosigl"  in n: return "Videosigle",  "videosigle",   "#BF94FF"
        
        if re.search(r'\btg\d*\b', n) or "telegiorn" in n:
            return "Telegiornali", "telegiornali", "#FFAB40"
            
        prima_en = prima.strip(":-–—,.()[]")
        for parole, categoria in VideoEngine._PRIME_INGLESI:
            if prima_en in parole:
                return categoria
        for parole, categoria in VideoEngine._PAROLE_INGLESI:
            if re.search(parole, n):
                return categoria

        # Se non rientra in nessuna categoria, va nella cartella dell'anno senza sottocartella
        return "", "spot", "#2ECC71"

    # ── ESTRAZIONE INFO (Senza Download) ──────────────────────────────────
    async def get_url_info(self, url: str) -> dict | None:
        """
        Ritorna info sul link (se è playlist, quanti video, titolo).
        Usa self.ytdlp_bin (exe esterno) — funziona nell'EXE one-folder.
        NOTA: NO --no-playlist così rileva correttamente le playlist.
        """
        c_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        cmd = [
            self.ytdlp_bin,
            "--dump-json",
            "--no-download",
            "--flat-playlist",   # elenca le entry senza scaricarle
            "--no-warnings",
            url                  # NO --no-playlist: vogliamo sapere se è playlist
        ]
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=c_flags
            )
            stdout, _ = await process.communicate()

            if not stdout:
                return None

            # Ogni riga è un JSON separato (una per entry della playlist)
            lines = [l for l in stdout.decode(errors="replace").splitlines() if l.strip()]
            if not lines:
                return None

            first       = json.loads(lines[0])
            is_playlist = len(lines) > 1 or first.get("_type") == "playlist"

            return {
                "is_playlist": is_playlist,
                "count":       len(lines),
                "title":       first.get("title", "Video singolo")
            }
        except Exception as e:
            await self.log(t("⚠️ Errore get_url_info: {e}", e=e), "red")
            return None

    # ── TXT DALLA DESCRIZIONE YOUTUBE ─────────────────────────────────────
    @staticmethod
    def _righe_txt(desc: str) -> list[str]:
        """Righe "mm:ss - Nome" ricavate dai timestamp della descrizione di un video."""
        righe = []
        for d_line in desc.splitlines():
            m = re.search(r"(\d{1,2}:\d{2}(?::\d{2})?)\s*[-:]?\s*(.+)", d_line.strip())
            if m and m.group(2).strip():
                righe.append(f"{m.group(1)} - {m.group(2).strip().strip('*_ –—')}")
            elif riga := leggi_riga_txt(d_line):   # orario in fondo: "Nome 0:00"
                righe.append(f"{riga[0]} - {riga[1]}")
        return righe

    @staticmethod
    def _nomi_descrizione(desc: str) -> list[str]:
        """
        Nomi della lista "Contenuto della sequenza:" delle descrizioni senza timestamp
        ("- Spot Aperol Barbieri"), in ordine; i separatori "****" tra le sequenze si saltano.
        """
        return [m.group(1).strip() for riga in desc.splitlines()
                if (m := re.match(r"\s*[-–•]\s*(.*\w.*)$", riga))]

    # yt-dlp mette nei nomi dei file varianti "larghe" dei caratteri vietati da Windows
    _LARGHI = str.maketrans({"⧸": "/", "＂": '"', "：": ":", "？": "?", "＊": "*",
                             "｜": "|", "＜": "<", "＞": ">", "＼": "\\"})

    @staticmethod
    def _norm_titolo(s: str) -> str:
        """Solo lettere e cifre minuscole: "25⧸4⧸1985 - RaiDue" e "2541985   RaiDue" coincidono."""
        return "".join(c for c in s.translate(VideoEngine._LARGHI).lower() if c.isalnum())

    @staticmethod
    def _query_da_file(vid_name: str) -> list[str]:
        """
        Testo da cercare su YouTube ricavato dal nome del file. Se la data ha perso le barre
        ("2541985 RaiDue ...") le rimette, provando entrambe le letture quando è ambigua
        ("1111985" -> 1/11/1985 e 11/1/1985): senza barre YouTube non trova il video.
        """
        t = re.sub(r"\s+", " ", os.path.splitext(vid_name)[0].translate(VideoEngine._LARGHI)).strip()
        m = re.match(r"(\d{2,4})((?:19|20)\d{2})\b\s*(.*)", t)
        if not m:
            return [t]
        gm, anno, resto = m.groups()
        varianti = []
        for i in range(1, len(gm)):
            g, me = gm[:i], gm[i:]
            if len(g) <= 2 and len(me) <= 2 and 1 <= int(g) <= 31 and 1 <= int(me) <= 12:
                varianti.append(f"{int(g)}/{int(me)}/{anno} {resto}".strip())
        return varianti or [t]

    async def cerca_txt_youtube(self, vid_name: str, solo_data: bool = False) -> dict:
        """
        Cerca su YouTube il video da cui viene vid_name (per titolo) e ne ricava il txt,
        per i video già scaricati senza txt. Non sceglie mai a caso: accetta solo un titolo
        uguale al nome del file (o di cui il nome è l'inizio, per i nomi troncati).
        Ritorna {"esito": "ok" | "no_timestamp" | "non_trovato" | "ambiguo" | "errore",
                 "messaggio": ..., "data" ("GG-MM-AAAA" dal titolo, o None) se il video è
                 stato trovato, "txt" solo se ok, "nomi" (lista senza orari) se no_timestamp}.
        solo_data: serve solo la data del titolo (verifica online), la descrizione non si legge.
        """
        c_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

        async def _yt(*args, timeout=60):
            p = await asyncio.create_subprocess_exec(
                self.ytdlp_bin, "--no-warnings", "--encoding", "utf-8", *args,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=c_flags)
            try:
                out, _ = await asyncio.wait_for(p.communicate(), timeout)
            except asyncio.TimeoutError:
                await kill_process_tree(p)
                raise RuntimeError(t("YouTube non risponde"))
            return out.decode("utf-8", errors="replace")

        def compatibili(cand, nf):
            return [(v, ch, tit) for v, (ch, tit) in cand.items()
                    if (nt := self._norm_titolo(tit)) == nf or (len(nf) >= 20 and nt.startswith(nf))]

        # I file doppioni hanno un segno in fondo al nome ("... prom[2]", "(2)", "- Copia")
        # che nessun titolo YouTube ha: solo se il nome intero non trova nulla si riprova senza.
        base, ext = os.path.splitext(vid_name)
        senza = re.sub(r"(?:\s*(?:\[\d+\]|\(\d+\)|-\s*cop(?:ia|y)))+\s*$", "", base, flags=re.I).strip()
        nomi = [base] + ([senza] if senza and senza != base else [])

        # Nei nomi troncati l'ultima parola è spezzata ("... e prom") e YouTube con quella
        # non trova nulla: se la ricerca completa fallisce si riprova senza l'ultima parola.
        # Il confronto dei titoli resta sul nome intero. Le letture di una data ambigua si
        # cercano sempre tutte, così due video compatibili risultano ambigui.
        try:
            for nome in nomi:
                nf = self._norm_titolo(nome)
                candidati = {}
                for q in self._query_da_file(nome + ext):
                    ricerche = [q] + ([q.rsplit(" ", 1)[0]] if len(q.split()) >= 4 else [])
                    for r in ricerche:
                        trovati = {}
                        out = await _yt("--flat-playlist", "--print", "%(id)s\t%(channel)s\t%(title)s",
                                        f"ytsearch8:{r}")
                        for riga in out.splitlines():
                            parti = riga.split("\t")
                            if len(parti) == 3:
                                trovati.setdefault(parti[0], (parti[1], parti[2]))
                        candidati.update(trovati)
                        if compatibili(trovati, nf):
                            break
                buoni = compatibili(candidati, nf)
                if buoni:
                    break
        except Exception as e:
            return {"esito": "errore", "messaggio": t("ricerca su YouTube non riuscita ({e})", e=e)}

        if len(buoni) > 1:
            esatti = [b for b in buoni if self._norm_titolo(b[2]) == nf]
            buoni = esatti or buoni
        if len(buoni) > 1:
            buoni = [b for b in buoni if b[1].lower() == "mdeplo"] or buoni
        if not buoni:
            return {"esito": "non_trovato", "messaggio": t("nessun video su YouTube con questo titolo")}
        if len(buoni) > 1:
            return {"esito": "ambiguo", "messaggio": t("più video con titolo compatibile: ")
                    + "; ".join(f'"{b[2]}"' for b in buoni[:3])}

        vid_id, canale, titolo = buoni[0]
        # La data del titolo vero ("25/4/1985 - ...") vale anche quando il nome del file
        # l'ha persa o resa ambigua ("2541985"), anche se la descrizione non ha timestamp
        from utils import extract_date_info
        data, _, colore = extract_date_info(titolo)
        data = data if colore == "green" else None
        if solo_data:
            return {"esito": "ok", "data": data, "messaggio": t("trovato \"{titolo}\" ({canale})", titolo=titolo, canale=canale)}
        try:
            desc = await _yt("--skip-download", "--print", "description",
                             f"https://www.youtube.com/watch?v={vid_id}")
        except Exception as e:
            return {"esito": "errore", "messaggio": t("descrizione di \"{titolo}\" non letta ({e})", titolo=titolo, e=e)}
        righe = self._righe_txt(desc)
        if not righe:
            return {"esito": "no_timestamp", "data": data, "nomi": self._nomi_descrizione(desc),
                    "messaggio": t("trovato \"{titolo}\" ({canale}), ma la descrizione non ha timestamp", titolo=titolo, canale=canale)}
        return {"esito": "ok", "txt": "\n".join(righe), "data": data,
                "messaggio": t("trovato \"{titolo}\" ({canale}), {n_righe} righe", titolo=titolo, canale=canale, n_righe=len(righe))}

    # ── DOWNLOAD PLAYLIST ─────────────────────────────────────────────────
    async def elenco_playlist(self, url: str) -> list[dict] | None:
        """Video della playlist (anche da un link "watch?v=...&list=..."), senza scaricarli."""
        c_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            p = await asyncio.create_subprocess_exec(
                self.ytdlp_bin, "--flat-playlist", "--yes-playlist", "--no-warnings",
                "--encoding", "utf-8", "--print", "%(id)s\t%(title)s", url,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=c_flags)
            out, _ = await asyncio.wait_for(p.communicate(), 180)
        except Exception as e:
            await self.log(t("⚠️ Elenco della playlist non letto: {e}", e=e), "red")
            return None
        voci = []
        for riga in out.decode("utf-8", errors="replace").splitlines():
            vid_id, _, titolo = riga.partition("\t")
            if vid_id.strip():
                voci.append({"id": vid_id.strip(), "titolo": titolo.strip()})
        return voci

    async def download_playlist(self, url: str, output_dir: str, state: dict,
                                generate_txt: bool, video_cb) -> dict | None:
        """
        Scarica la playlist un video alla volta, con lo stesso procedimento del video singolo
        (txt compreso). video_cb(risultato) viene chiamata appena ogni video è pronto, così
        finisce subito in coda. I video già in archive.txt vengono saltati: rimettendo lo
        stesso link dopo uno Stop si riparte dal primo che manca.
        """
        voci = await self.elenco_playlist(url)
        if not voci:
            await self.log(t("⚠️ Nessun video trovato nella playlist."), "orange")
            return None
        archivio = set()
        try:
            with open(os.path.join(output_dir, "archive.txt"), "r", encoding="utf-8") as f:
                archivio = {r.split()[1] for r in f if len(r.split()) == 2}
        except OSError:
            pass

        n = len(voci)
        esito = {"totale": n, "scaricati": 0, "saltati": 0, "errori": 0}
        await self.log(t("📃 Playlist: {n} video.", n=n), "cyan")
        try:
            for i, v in enumerate(voci, 1):
                if not state.get("running", True):
                    break
                self._prefisso_progresso = t("Playlist {i}/{n} · ", i=i, n=n)
                if v["id"] in archivio:
                    esito["saltati"] += 1
                    await self.log(t("⏭️ Playlist {i}/{n}: {v1} — già scaricato.", i=i, n=n, v1=v['titolo']), "grey")
                    continue
                await self.log(t("📃 Playlist {i}/{n}: {v1}", i=i, n=n, v1=v['titolo']), "cyan")
                risultato = await self.download_youtube(
                    f"https://www.youtube.com/watch?v={v['id']}", output_dir, state, generate_txt)
                if risultato:
                    esito["scaricati"] += 1
                    await video_cb(risultato)
                elif state.get("running", True):
                    esito["errori"] += 1
        finally:
            self._prefisso_progresso = ""
        esito["interrotta"] = not state.get("running", True)
        await self.log(
            (t("📃 Playlist interrotta: {v1} scaricati, {v2} già presenti", v1=esito['scaricati'], v2=esito['saltati'])
             if esito["interrotta"] else
             t("📃 Playlist finita: {v1} scaricati, {v2} già presenti", v1=esito['scaricati'], v2=esito['saltati']))
            + (t(", {v1} non riusciti", v1=esito['errori']) if esito["errori"] else "")
            + (t(" — rimetti lo stesso link per riprendere.") if esito["interrotta"] else "."),
            "orange" if esito["interrotta"] or esito["errori"] else "green")
        return esito

    # Errori di yt-dlp per cui riprovare non serve
    _ERRORI_DEFINITIVI = ("video unavailable", "private video", "has been removed", "is not available",
                          "copyright", "account associated with this video has been terminated")

    @staticmethod
    def _motivo_ytdlp(righe_errore: list, codice: int) -> str:
        """Il motivo di un fallimento di yt-dlp in parole chiare, dal suo messaggio d'errore."""
        errori = [r for r in righe_errore if r.upper().startswith("ERROR")] or righe_errore
        if not errori:
            return t("yt-dlp si è chiuso con codice {codice}, senza dire perché", codice=codice)
        testo = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*[\w-]+:\s*)?", "", errori[-1]).strip()
        basso = testo.lower()
        if "403" in basso:
            return t("YouTube ha rifiutato di continuare il download (errore 403)")
        if "429" in basso or "too many requests" in basso:
            return t("YouTube sta limitando le richieste (errore 429): aspetta qualche minuto")
        if "sign in to confirm" in basso:
            return t("YouTube chiede una verifica (\"Sign in to confirm\"): aspetta qualche minuto e riprova")
        if any(x in basso for x in ("getaddrinfo", "timed out", "connection", "urlopen error", "network")):
            return t("problema di connessione ({v1})", v1=testo[:120])
        if "video unavailable" in basso or "private video" in basso or "removed" in basso:
            return t("il video non è disponibile su YouTube ({v1})", v1=testo[:120])
        return testo[:200]

    # ── DOWNLOAD YOUTUBE ──────────────────────────────────────────────────
    async def download_youtube(self, url: str, output_dir: str, state: dict,
                               generate_txt: bool = True) -> list[tuple[str, str | None]] | None:
        """
        Scarica tramite yt-dlp.exe esterno.
        Strategia: snapshot file prima/dopo per trovare cosa è stato scaricato.
        generate_txt=False: niente .txt (download diretto).
        """
        c_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        archive = os.path.join(output_dir, "archive.txt")
        outtmpl = os.path.join(output_dir, "%(title)s.%(ext)s")

        # Snapshot pre-download: registra tutti i video già presenti
        def _snapshot():
            snap = {}
            try:
                for fname in os.listdir(output_dir):
                    if fname.lower().endswith(ESTENSIONI_VIDEO):
                        fp = os.path.join(output_dir, fname)
                        snap[fp] = os.path.getmtime(fp)
            except Exception:
                pass
            return snap

        files_before = _snapshot()

        cmd = [
            self.ytdlp_bin,
            "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "--no-playlist",
            "--download-archive", archive,
            "-o", outtmpl,
            "--no-warnings",
            "--no-check-certificates",
            "--progress",   # forza output % anche con stderr=PIPE (no TTY)
            "--newline",    # una riga per aggiornamento %
            "--write-description",
            url
        ]

        await self.log(t("⬇️ Avvio download YouTube..."), "cyan")

        last_filepath = None
        logged_start  = False
        video_title   = "video"

        try:
            # YouTube ogni tanto interrompe un download a metà (errore 403): rilanciando,
            # yt-dlp chiede un collegamento nuovo e riprende dal pezzo già scaricato
            TENTATIVI = 3
            LOG.info("yt-dlp: %s", " ".join(cmd))
            for tentativo in range(1, TENTATIVI + 1):
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,  # yt-dlp manda tutto su stdout
                    stderr=asyncio.subprocess.PIPE,  # teniamo aperto per sicurezza
                    creationflags=c_flags
                )
                self._current_proc = process

                async def _read_progress():
                    nonlocal logged_start, video_title
                    if process.stdout is None:
                        return
                    buf = b""
                    while True:
                        if not state.get("running", True):
                            break
                        # Timeout: lo Stop deve funzionare anche se yt-dlp resta in silenzio
                        try:
                            chunk = await asyncio.wait_for(process.stdout.read(256), timeout=0.5)
                        except asyncio.TimeoutError:
                            continue
                        if not chunk:
                            break
                        buf += chunk
                        # Splitta su \r e \n — yt-dlp usa \r per sovrascrivere la riga
                        while b"\r" in buf or b"\n" in buf:
                            for sep in (b"\r", b"\n"):
                                if sep in buf:
                                    line_b, buf = buf.split(sep, 1)
                                    line = line_b.decode("utf-8", errors="replace").strip()
                                    if not line:
                                        continue
                                    if "Destination:" in line:
                                        # Cattura il nome file dalla riga "Destination: /path/NomeVideo.mp4"
                                        dest = line.split("Destination:")[-1].strip()
                                        base = os.path.splitext(os.path.basename(dest))[0]
                                        video_title = re.sub(r'\.\w+\d+$', '', base)
                                    if "[download]" in line and "%" in line:
                                        if not logged_start:
                                            await self.log(t("⬇️ Download: {video_title}", video_title=video_title), "yellow")
                                            logged_start = True
                                        m = re.search(r"([\d.]+)%", line)
                                        if m:
                                            try:
                                                p = float(m.group(1)) / 100.0
                                                await self.progress(p, f"{self._prefisso_progresso}⬇️ {int(p * 100)}% — {video_title}")
                                            except ValueError:
                                                pass
                                    break

                # I messaggi d'errore di yt-dlp arrivano su stderr: si leggono mentre scarica,
                # per sapere il motivo vero di un fallimento (e per non bloccare il processo)
                righe_errore = []

                async def _read_errori():
                    if process.stderr is None:
                        return
                    while True:
                        riga = await process.stderr.readline()
                        if not riga:
                            break
                        testo = riga.decode("utf-8", errors="replace").strip()
                        if testo:
                            righe_errore.append(testo)
                            LOG.warning("yt-dlp: %s", testo)

                lettura_errori = asyncio.ensure_future(_read_errori())
                await _read_progress()
                if not state.get("running", True):
                    await kill_process_tree(process)
                await process.wait()
                try:
                    await asyncio.wait_for(lettura_errori, 5)
                except (asyncio.TimeoutError, Exception):
                    lettura_errori.cancel()
                self._current_proc = None

                if not state.get("running", True):
                    await self.log(t("🛑 Download interrotto."), "orange")
                    return None

                if process.returncode == 0:
                    break
                motivo = self._motivo_ytdlp(righe_errore, process.returncode)
                definitivo = any(x in " ".join(righe_errore).lower() for x in self._ERRORI_DEFINITIVI)
                if tentativo == TENTATIVI or definitivo:
                    await self.log(t("❌ Download non riuscito")
                                   + (t(" dopo {tentativo} tentativi", tentativo=tentativo) if tentativo > 1 else "")
                                   + f": {motivo}", "red")
                    return None
                await self.log(t("⚠️ Download interrotto: {motivo}. Riprovo fra 5 secondi (tentativo {v1} di "
                                 "{TENTATIVI})...", motivo=motivo, v1=tentativo + 1, TENTATIVI=TENTATIVI), "orange")
                for _ in range(10):
                    if not state.get("running", True):
                        await self.log(t("🛑 Download interrotto."), "orange")
                        return None
                    await asyncio.sleep(0.5)

            await self.progress(1.0, t("Download completato."))
            await self.log(t("✅ Download completato."), "green")

            # Confronta snapshot: file nuovo = quello appena scaricato
            files_after = _snapshot()
            new_files = [fp for fp in files_after if fp not in files_before]

            if new_files:
                last_filepath = max(new_files, key=lambda fp: files_after[fp])
            else:
                # Nessun file nuovo = era gia in archivio
                existing = sorted(files_after.items(), key=lambda x: x[1], reverse=True)
                if existing:
                    last_filepath = existing[0][0]
                    await self.log(t("ℹ️ Video già scaricato, aggiunto alla coda."), "cyan")

            if not last_filepath:
                await self.log(t("⚠️ Nessun file trovato dopo il download."), "orange")
                return None

            vid_basename = os.path.basename(last_filepath)
            txt_basename = ""
            desc_path    = os.path.splitext(last_filepath)[0] + ".description"

            if generate_txt:
                desc = ""
                if os.path.exists(desc_path):
                    try:
                        with open(desc_path, "r", encoding="utf-8", errors="replace") as df:
                            desc = df.read()
                        os.remove(desc_path)
                    except Exception:
                        pass
                txt_lines = self._righe_txt(desc)
                if txt_lines:
                    txt_basename = os.path.splitext(vid_basename)[0] + ".txt"
                    with open(os.path.join(output_dir, txt_basename), "w", encoding="utf-8") as tf:
                        tf.write("\n".join(txt_lines))
                elif generate_txt:
                    await self.log(t("ℹ️ Nessun timestamp nella descrizione — TXT non generato."), "orange")
                    txt_basename = None
            else:
                if os.path.exists(desc_path):
                    try: os.remove(desc_path)
                    except Exception: pass

            processed_files = [(vid_basename, txt_basename)]
            await self.log(t("✅ Operazione conclusa: {n_processed_files} video pronti.", n_processed_files=len(processed_files)), "green")
            return processed_files

        except Exception as ex:
            self._current_proc = None
            await self.log(t("⚠️ Errore download YouTube: {ex}", ex=ex), "red")
            return None
