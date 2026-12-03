"""O que cada nó aplicou, na ordem dele, e o cenário "COMMIT atrasado".

Como o ISS (sndeliver.go no Go): o nó aplica os SNs dos seus grupos juntos, em ordem, e espera
o SN que falta. A cross-op é aplicada na maior posição entre os grupos que ela toca; cada grupo
avisa os outros da posição da sua cópia (SN_POS). Isso dá ordem total global.
"""

from mirbftview.protocol.types import Message, MsgType, Phase

KEY = "commit_atrasado"
HELD_MAX = 4      # COMMITs retidos até liberar mesmo sem ninguém esperando
HELD_ROUNDS = 8   # rodadas que o COMMIT fica retido depois de o nó começar a esperar


def _par(st):
    """Dois grupos de dados com ao menos dois nós em comum."""
    data = [g for g in st.groups if g.id != 0]
    for i, g in enumerate(data):
        for h in data[i + 1:]:
            if len(set(g.members) & set(h.members)) >= 2:
                return g, h
    return None, None


def commit_targets(st, req, members):
    """Membros que recebem o COMMIT agora (tira o nó atrasado pelo cenário)."""
    if st.scenarios.get(KEY, False) and KEY not in st.scen_done and req.members:
        g, h = _par(st)
        if h is not None and req.group_id == h.id:
            late = [n for n in h.members if n in g.members and n != req.leader and n not in st.down_nodes]
            if late:
                st.scen_done.add(KEY)
                st.node_held[(late[-1], h.id)] = {"round": st.round_count, "leader": req.leader,
                                                  "queue": [], "sent": False}
                st.log_event(Phase.COMMIT, "Cenario: COMMIT atrasado",
                             f"O COMMIT de G{h.id} SN={req.sn} demora a chegar ao Node {late[-1]}.\n"
                             f"O quorum ja existe: o grupo decide e responde normalmente.", "orange")
    return [n for n in members if (n, req.group_id) not in st.node_held]


def apply(st, req):
    """Cada membro do grupo recebe a decisão (ou a guarda, se o COMMIT dele está atrasado)."""
    from mirbftview.engine.phases import bucket_remove
    lote = [{"sn": req.sn, "idx": i, "group": req.group_id, "label": m["label"],
             "payload": m.get("payload") or "", "cross": bool(m.get("cross")),
             "touched": list(m.get("touched") or [req.group_id]), "round": st.round_count}
            for i, m in enumerate(req.members)]
    for nid in st.groups[req.group_id].members:
        if nid in st.down_nodes:
            continue
        held = st.node_held.get((nid, req.group_id))
        if held is not None:
            # Só a aplicação atrasa; a cópia sai do bucket para o nó não a propor de novo.
            bucket_remove(st, nid, list(getattr(req, "_batch_items", [])))
            if lote:
                held["queue"].append((req.sn, [dict(e) for e in lote]))
            continue
        _decide(st, nid, req.group_id, req.sn, [dict(e) for e in lote])
    _send_pos(st, req, lote)


# ── Entrega por SN ─────────────────────────────────────────────────────────

def _nd(st, nid):
    """Estado de entrega do nó: próximo SN de cada grupo, itens prontos, cross-ops em aberto."""
    d = st.node_dec.get(nid)
    if d is None:
        em = st.epoch_mgr
        groups = [g for g in st.nodes[nid].groups if g != 0]
        d = st.node_dec[nid] = {"next": {g: em._data_group_index.get(g, 0) for g in groups},
                                "ready": [], "known": {}, "copies": {}, "open": {},
                                "done": set(), "wait": ""}
    return d


def _decide(st, nid, gid, sn, lote):
    d = _nd(st, nid)
    if gid not in d["next"] or sn < d["next"][gid]:
        return
    for e in lote:
        pos = (e["sn"], e["idx"])
        if not e["cross"]:
            d["ready"].append((pos, e))
            continue
        lab = e["label"]
        if lab in d["done"] or gid in d["copies"].setdefault(lab, {}):
            continue
        d["known"].setdefault(lab, {}).setdefault(gid, pos)
        d["copies"][lab][gid] = e
        d["open"][lab] = e["touched"]
        _close(d, lab)
    d["next"][gid] = sn + st.epoch_mgr.sn_stride
    _drain(st, nid)


def _close(d, lab):
    """Com todas as posições e as cópias dos grupos do nó, a cross-op fica pronta na maior."""
    touched = d["open"][lab]
    known = d["known"].get(lab, {})
    if any(g not in known for g in touched):
        return
    if any(g in d["next"] and g not in d["copies"].get(lab, {}) for g in touched):
        return
    final = max(known[g] for g in touched)
    e = next(iter(d["copies"][lab].values()))
    d["ready"].append((final, dict(e, sn=final[0], group=e["group"])))
    del d["open"][lab]


def _drain(st, nid):
    d = _nd(st, nid)
    f_sn = min(d["next"].values())
    limit = (f_sn, 0)
    why = "espera SN %d de G%d" % (f_sn, min(g for g, s in d["next"].items() if s == f_sn))
    for lab, touched in d["open"].items():
        lb = (0, 0)
        for g in touched:
            p = d["known"].get(lab, {}).get(g)
            if p is None and g in d["next"]:
                p = (d["next"][g], 0)
            if p is not None and p > lb:
                lb = p
        if lb < limit:
            limit = lb
            falta = [g for g in touched if g not in d["known"].get(lab, {})]
            why = f"espera a posição de {lab} em G{falta[0]}" if falta else why
    d["ready"].sort(key=lambda t: t[0])
    log = st.node_log.setdefault(nid, [])
    while d["ready"] and d["ready"][0][0] < limit:
        _, e = d["ready"].pop(0)
        if e["cross"]:
            d["done"].add(e["label"])
        log.append(dict(e, round=st.round_count))
    d["wait"] = why if d["ready"] else ""


def _send_pos(st, req, lote):
    """O líder avisa a posição de cada cross-op aos membros dos outros grupos tocados."""
    for e in lote:
        if not e["cross"]:
            continue
        alvo = sorted({n for g in e["touched"] if g != req.group_id
                       for n in st.groups[g].members} - set(st.groups[req.group_id].members))
        for n in alvo:
            if n in st.down_nodes:
                continue
            st.extra_messages.append(Message(
                MsgType.SN_POS, req.leader, n, label=f"POS {e['label']} G{req.group_id} SN{req.sn}",
                detail=f"cross-op {e['label']} ficou no SN {req.sn} de G{req.group_id}",
                sn=req.sn, color="#7FD1FF",
                on_arrive=(lambda st_, n=n, lab=e["label"], g=req.group_id, p=(e["sn"], e["idx"]),
                           t=e["touched"]: _pos_arrived(st_, n, lab, g, p, t))))


def _pos_arrived(st, nid, lab, gid, pos, touched):
    d = _nd(st, nid)
    if lab in d["done"] or gid in d["known"].get(lab, {}):
        return
    d["known"].setdefault(lab, {})[gid] = pos
    d["open"].setdefault(lab, touched)
    _close(d, lab)
    _drain(st, nid)


def waiting_on(st, gid, sn):
    """Algum nó do grupo tem item pronto depois do SN `sn` deste grupo (precisa dele preenchido)."""
    for nid in st.groups[gid].members:
        d = st.node_dec.get(nid)
        if d and d["next"].get(gid) == sn and any(p[0] > sn for p, _ in d["ready"]):
            return nid
    return None


# ── Cenário ──────────────────────────────────────────────────────────────────────────────

def _arrived(st, nid, gid):
    held = st.node_held.pop((nid, gid), None)
    if held is None:
        return
    for sn, lote in held["queue"]:
        _decide(st, nid, gid, sn, lote)
    st.log_event(Phase.COMMIT, "COMMIT atrasado chegou",
                 f"Node {nid} aplica G{gid} SN={[sn for sn, _ in held['queue']]} so agora", "green")


def step(st):
    """Uma rodada do cenário: libera COMMITs retidos e envia o próximo comando."""
    msgs = []
    for (nid, gid), held in list(st.node_held.items()):
        if held["sent"] or not held["queue"]:
            continue
        # Libera algumas rodadas depois de o nó ter algo pronto esperando por este SN.
        d = st.node_dec.get(nid)
        sn = held["queue"][0][0]
        if d and any(p[0] > sn for p, _ in d["ready"]):
            held.setdefault("blocked", st.round_count)
        passou = "blocked" in held and st.round_count > held["blocked"] + HELD_ROUNDS
        if not passou and len(held["queue"]) < HELD_MAX:
            continue
        held["sent"] = True
        sn = held["queue"][0][0]
        msgs.append(Message(MsgType.COMMIT, held["leader"], nid, label=f"COMMIT sn={sn} (atrasado)",
                            detail=f"sn={sn} groupId={gid}", sn=sn, color="#FFB020",
                            on_arrive=(lambda st_, n=nid, g=gid: _arrived(st_, n, g))))
    return msgs + _comandos(st)


def _comandos(st):
    if not st.scenarios.get(KEY, False) or not st.prepared or st.order_demo > 2 or st.pending_info:
        return []
    g, h = _par(st)
    if g is None:
        return []
    from mirbftview.engine.tick import inject_client_command
    cmds = ([f"put {g.id} x 10", f"put {h.id} y 10"], [f"get {g.id} x"], [f"get {h.id} y"])[st.order_demo]
    st.order_demo += 1
    st.messages = []
    for c in cmds:
        inject_client_command(st, 0, c)
    msgs, st.messages = st.messages, []
    return msgs


def inversions(st, nid):
    """{outro nó: [(a, b), ...]}: pares que nid aplicou como a, b e o outro como b, a."""
    def seq(n):
        pos = {}
        for i, e in enumerate(st.node_log.get(n, [])):
            pos[e["label"]] = (i, e)          # cross-op em dois grupos do nó: vale a última
        return [e for _, e in sorted(pos.values(), key=lambda t: t[0])]

    mine, out = seq(nid), {}
    for other in st.node_log:
        if other == nid:
            continue
        theirs = {e["label"]: i for i, e in enumerate(seq(other))}
        com = [e for e in mine if e["label"] in theirs]
        pares = [(a, b) for i, a in enumerate(com) for b in com[i + 1:]
                 if theirs[a["label"]] > theirs[b["label"]]]
        if pares:
            out[other] = pares
    return out
