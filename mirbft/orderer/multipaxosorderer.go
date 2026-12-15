// MultiPaxos Orderer - Gerencia consenso MultiPaxos para um grupo.
// Standalone (broadcast) ou Multicast child (um grupo específico).
package orderer

import (
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"google.golang.org/protobuf/proto"
	"github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/announcer"
	"github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/config"
	"github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/crypto"
	mirlog "github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/log"
	"github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/manager"
	"github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/membership"
	"github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/messenger"
	pb "github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/protobufs"
	logger "github.com/rs/zerolog/log"
)

type AnnounceFn func(sn int32, batch *pb.Batch, metadata []byte)

// mpxDispatcher é um mapa concorrente sn -> *mpxInstance (sync.Map): dá acesso à instância
// responsável por um número de sequência sem precisar de um mutex explícito no chamador.
type mpxDispatcher struct { mm sync.Map }
func (d *mpxDispatcher) load(sn int32) (*mpxInstance, bool) {
	if v, ok := d.mm.Load(sn); ok { return v.(*mpxInstance), true }
	return nil, false
}
// loadOrStore registra inst para sn, ou devolve a que já existia (loaded=true).
func (d *mpxDispatcher) loadOrStore(sn int32, inst *mpxInstance) (*mpxInstance, bool) {
	v, loaded := d.mm.LoadOrStore(sn, inst)
	return v.(*mpxInstance), loaded
}

type MultiPaxosOrderer struct {
	segmentChan    chan manager.Segment          // segmentos novos publicados pelo manager (consumido por Start)
	dispatcher     mpxDispatcher                 // sn -> instância MultiPaxos ativa para esse SN
	last           int32                         // maior SN já finalizado/estabilizado; mensagens com sn <= last são ignoradas
	instMu         sync.RWMutex                  // protege a leitura+escrita condicional de "last" em killSegment
	startOnce      sync.Once                     // garante que Start() só arma a goroutine de segmentos uma vez
	emit           func(pm *pb.ProtocolMessage)  // envia uma mensagem de protocolo aos peers do grupo (ou broadcast)
	announce       AnnounceFn                    // callback chamado quando um SN é comitado, entrega ao log local
	maxBatchSize   int                           // tamanho máximo de batch ao cortar requisições (config.Config.BatchSize)
	proposeEvery   time.Duration                 // período do ticker que dispara tick()/ProposeIfDue() por SN
	am             *AtomicMulticast              // registro de grupos/membros compartilhado (multicast atômico)
	ownedGroupID   uint32                        // grupo de dados administrado por este orderer (0 = broadcast/standalone)
	skipHandlerRegistration bool                 // true quando este orderer é filho de um MultiPaxosMulticastOrderer
	commits        commitSignal                  // acorda o laço de proposta a cada SN comitado

	// Checkpoint por grupo (ver comentário em recordGroupCommit): como cada nó só enxerga as
	// decisões dos grupos dos quais é membro, o checkpoint global do Manager (mirlog, baseado em
	// firstEmptySN sobre o log intercalado inteiro) nunca estabiliza para a maioria dos nós.
	// Esses dois campos substituem essa dependência por um progresso contado localmente, só
	// dentro deste grupo -- sem round-trip de rede, pois o próprio COMMIT do MultiPaxos (maioria
	// de ACCEPTED) já é a prova de durabilidade que um checkpoint normalmente buscaria confirmar
	// (válido porque o MultiPaxos só tolera falhas de parada, não Byzantine).
	groupCommitCount  int32 // atomic: quantos SNs este grupo já comitou localmente, nesta réplica
	groupCheckpointSN int32 // atomic: maior SN deste grupo confirmado como ponto estável

	// Fase 1 uma vez por líder (só com LeaderPolicy=Single): a promessa vale para todos os SNs
	// do grupo, e o líder já preparado pula o PREPARE nos SNs seguintes.
	grpMu             sync.Mutex
	grpPromised       uint64 // maior ballot prometido neste grupo
	grpPrepared       bool   // o líder já tem maioria de promessas para grpPreparedBallot
	grpPreparedBallot int64
}

// commitSignal acorda todos os laços que esperam um commit (fecha o canal e cria outro).
type commitSignal struct {
	mu sync.Mutex
	ch chan struct{}
}

func (c *commitSignal) wait() <-chan struct{} {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.ch == nil {
		c.ch = make(chan struct{})
	}
	return c.ch
}

func (c *commitSignal) fire() {
	c.mu.Lock()
	if c.ch != nil {
		close(c.ch)
		c.ch = nil
	}
	c.mu.Unlock()
}

func singleLeader() bool { return config.Config.LeaderPolicy == "Single" }

// promiseGroup registra a promessa do ballot b para o grupo; false se já prometeu um maior.
func (o *MultiPaxosOrderer) promiseGroup(b uint64) bool {
	o.grpMu.Lock()
	defer o.grpMu.Unlock()
	if b < o.grpPromised {
		return false
	}
	o.grpPromised = b
	return true
}

func (o *MultiPaxosOrderer) groupPromised() uint64 {
	o.grpMu.Lock()
	defer o.grpMu.Unlock()
	return o.grpPromised
}

func (o *MultiPaxosOrderer) setGroupPrepared(b int64, ok bool) {
	o.grpMu.Lock()
	o.grpPrepared, o.grpPreparedBallot = ok, b
	o.grpMu.Unlock()
}

func (o *MultiPaxosOrderer) groupPreparedFor(b int64) bool {
	o.grpMu.Lock()
	defer o.grpMu.Unlock()
	return o.grpPrepared && o.grpPreparedBallot == b
}

func (o *MultiPaxosOrderer) Init(mgr manager.Manager) {
	o.last = -1
	o.maxBatchSize = int(config.Config.BatchSize)
	o.proposeEvery = config.Config.BatchTimeout
	if o.am == nil {
		if GetGlobalMulticastOrderer() != nil {
			o.am = GetGlobalMulticastOrderer().am
		} else {
			// Broadcast: um único grupo, o 0, com todos os nós.
			o.am = NewAtomicMulticast()
			o.am.DefineGroup(0, membership.AllNodeIDs()...)
		}
	}
	o.emit = func(pm *pb.ProtocolMessage) {
		mpx := pm.GetMultipaxos()
		if mpx == nil {
			for _, nid := range membership.AllNodeIDs() { messenger.EnqueueMsg(pm, nid) }
			return
		}
		groupID := extractGroupID(mpx) // broadcast: grupo 0 com todos os nós
		if o.am != nil {
			if members := o.am.GetGroupMembers(groupID); len(members) > 0 {
				for _, nid := range members { messenger.EnqueueMsg(pm, nid) }
				return
			}
		}
		for _, nid := range membership.AllNodeIDs() { messenger.EnqueueMsg(pm, nid) }
	}
	if !o.skipHandlerRegistration {
		o.segmentChan = mgr.SubscribeOrderer()
		messenger.OrdererMsgHandler = o.HandleMessage
	}
	o.announce = func(sn int32, b *pb.Batch, metadata []byte) {
		if b == nil { return }
		if len(b.Requests) == 0 {
			shouldRespond := true
			batchBytes, _ := proto.Marshal(b)
			now := time.Now().UnixNano()
			announcer.Announce(&mirlog.Entry{Sn: sn, Batch: b, Digest: crypto.Hash(batchBytes),
				ShouldRespond: &shouldRespond, ProposeTs: now, CommitTs: now})
			o.recordGroupCommit(sn)
			return
		}
		var digest []byte
		if len(metadata) > 0 { digest = metadata } else {
			batchBytes, _ := proto.Marshal(b); digest = crypto.Hash(batchBytes)
		}
		shouldRespond := true
		var proposeTs, commitTs int64
		if inst, ok := o.dispatcher.load(sn); ok && inst != nil {
			proposeTs = inst.acceptTs; commitTs = inst.lastAcceptedTs
		}
		now := time.Now().UnixNano()
		if proposeTs == 0 { proposeTs = now }
		if commitTs == 0 { commitTs = now }
		announcer.Announce(&mirlog.Entry{Sn: sn, Batch: b, Digest: digest,
			ShouldRespond: &shouldRespond, ProposeTs: proposeTs, CommitTs: commitTs})
		o.recordGroupCommit(sn) // a notificação ao proxy sai na entrega (deliverGroup)
	}
	fmt.Printf("[MPX] Init ok; cfg: batchSize=%d batchTimeout=%s leaderPolicy=%s\n",
		o.maxBatchSize, o.proposeEvery, strings.ToLower(config.Config.LeaderPolicy))
}

func (o *MultiPaxosOrderer) Start(wg *sync.WaitGroup) {
	o.startOnce.Do(func() {
		if o.segmentChan != nil {
			go func() {
				for seg := range o.segmentChan {
					logger.Info().Int32("firstSN", seg.FirstSN()).Int32("lastSN", seg.LastSN()).Msg("MultiPaxos new segment")
					o.runSegment(seg)
					go o.killSegment(seg)
				}
			}()
		}
	})
}

func (o *MultiPaxosOrderer) HandleMessage(pm *pb.ProtocolMessage) {
	sn := pm.Sn
	// MissingEntry catch-up responses are for SNs this node fell behind on -- by definition
	// often <= o.last once other segments have since progressed. Exempt them from the
	// staleness filter below, or a legitimately fetched entry would be silently dropped here
	// and the requesting node would retry forever without ever being able to apply it.
	if _, isMissingEntry := pm.Msg.(*pb.ProtocolMessage_MissingEntry); !isMissingEntry {
		if sn <= atomic.LoadInt32(&o.last) { return }
	}
	mpx := pm.GetMultipaxos()
	if mpx != nil {
		groupID := extractGroupID(mpx)
		if o.am != nil {
			members := o.am.GetGroupMembers(groupID)
			if members != nil {
				found := false
				for _, m := range members { if m == pm.SenderId { found = true; break } }
				if !found { return }
			}
		}
	}
	inst, ok := o.dispatcher.load(sn)
	if !ok || inst == nil {
		n := o.ensureInstance(sn)
		if mpx != nil { n.bucketId = extractGroupID(mpx) }
		var loaded bool
		if inst, loaded = o.dispatcher.loadOrStore(sn, n); !loaded { inst.startWorkers() }
	}
	inst.enqueue(pm)
}

func (o *MultiPaxosOrderer) HandleEntry(e *mirlog.Entry) {
	if e == nil { return }
	o.HandleMessage(&pb.ProtocolMessage{SenderId: -1, Sn: e.Sn,
		Msg: &pb.ProtocolMessage_MissingEntry{MissingEntry: &pb.MissingEntry{
			Sn: e.Sn, Batch: e.Batch, Digest: e.Digest, Aborted: e.Aborted, Suspect: e.Suspect, Proof: "Dummy Proof.",
		}}})
}

func (o *MultiPaxosOrderer) runSegment(seg manager.Segment) {
	groupId := o.ownedGroupID
	isBroadcast := !o.skipHandlerRegistration

	// snOffset é a posição deste grupo no intercalamento global de SN (stride = numGroups).
	// Broadcast (MultiPaxos simples, sem grupos): stride = nós/líderes paralelos, offset = ID do nó.
	// Multicast: stride = nº de grupos, offset = posição do grupo na lista (GroupIndex).
	var numGroups, snOffset int32
	if isBroadcast {
		numGroups = int32(len(membership.AllNodeIDs()))
		snOffset = int32(groupId)
	} else {
		idx, total := o.am.GroupIndex(groupId)
		if idx < 0 { idx, total = 0, 1 } // salvaguarda; não deveria acontecer pra um grupo real
		numGroups, snOffset = total, idx
	}
	if numGroups == 0 { numGroups = 1 }

	// Cada segmento roda em paralelo (um por líder, SNs interleaved)
	// NÃO cancela segmentos anteriores — múltiplos líderes operam simultaneamente
	var stopCh chan struct{}
	stopCh = make(chan struct{})

	members := o.am.GetGroupMembers(groupId)
	if members == nil {
		fmt.Printf("[MPX] SEGMENT SKIP group=%d members=nil (ownedGroupID=%d, definedGroups=%v)\n", groupId, o.ownedGroupID, o.am.GetDefinedGroups())
		return
	}
	groupLeader := o.am.GetGroupLeaderForSegment(groupId, seg.FirstSN(), numGroups)
	fmt.Printf("[MPX] SEGMENT group=%d firstSN=%d lastSN=%d members=%v leader=%d ownID=%d\n",
		groupId, seg.FirstSN(), seg.LastSN(), members, groupLeader, membership.OwnID)

	go func(gid uint32, offset int32) {
		t := time.NewTicker(o.proposeEvery)
		defer t.Stop()
		// Ponto de partida deste grupo no intercalamento: firstSN + offset (posição do grupo).
		currentSN := seg.FirstSN() + offset

		// Broadcast: percorre exatamente os SNs que o Manager atribuiu a este segmento (SNs()).
		// Com Single, são todos os SNs do epoch (0,1,2,...); com vários líderes, o Manager já
		// intercala os SNs entre os segmentos. Andar com passo = nº de nós (como no multicast)
		// deixava 4 de cada 5 SNs sem ninguém propondo: o checkpoint nunca fechava e o broadcast
		// parava depois do primeiro segmento.
		var sns []int32
		idx := 0
		if isBroadcast {
			sns = seg.SNs()
			if len(sns) == 0 { return }
			currentSN = sns[0]
		}
		// Multicast: o grupo percorre seus SNs (offset, offset+numGroups, ...) sem fim, num único
		// laço. Antes o laço parava no fim do segmento e só continuava se o checkpoint do grupo
		// caísse exatamente no último SN dele; quando não caía, o grupo parava de propor em
		// silêncio e a vazão ia caindo ao longo do experimento.
		// ahead(k): k-ésimo SN a partir do atual; false se passa do fim do segmento (broadcast).
		ahead := func(k int) (int32, bool) {
			if isBroadcast {
				if idx+k >= len(sns) { return 0, false }
				return sns[idx+k], true
			}
			return currentSN + int32(k)*numGroups, true
		}
		done := func() bool { _, ok := ahead(0); return !ok }
		advance := func() {
			if isBroadcast {
				idx++
				if idx < len(sns) { currentSN = sns[idx] }
				return
			}
			currentSN += numGroups
		}
		window := config.Config.MaxInFlightSNs
		if window < 1 { window = 1 }
		// Multicast: o líder não abre SN muito à frente do grupo mais lento deste nó.
		var snd *SNDeliverer
		if !isBroadcast {
			if mo := GetGlobalMulticastOrderer(); mo != nil { snd = mo.snd }
		}
		limit := 2 * int32(window) * numGroups

		// Instâncias da janela já preparadas (evita pegar o mutex delas a cada volta).
		insts := map[int32]*mpxInstance{}
		ticked := false
		for {
			woke := o.commits.wait() // antes de olhar o log, para não perder um commit
			var adv <-chan struct{}
			if snd != nil { adv = snd.Advanced() }
			braked := false
			// Aplica em ordem os SNs já comitados e já segue para o próximo, sem esperar o tique.
			for !done() {
				entry := mirlog.GetEntry(currentSN)
				if entry == nil { break }
				o.applyEntryInOrder(gid, currentSN, entry.Batch)
				delete(insts, currentSN)
				advance()
			}
			if done() { return }
			// Até "window" SNs em andamento; a aplicação continua em ordem.
			now := time.Now()
			for k := 0; k < window; k++ {
				sn, ok := ahead(k)
				if !ok { break }
				// Antes de criar: criar a instância já dispara a proposta (SetMembers).
				if snd != nil && snd.Ahead(sn, limit) {
					braked = true
					break
				}
				inst := insts[sn]
				if inst == nil {
					inst = o.getOrCreateInstance(sn, gid, seg, members)
					insts[sn] = inst
				}
				if ticked { go inst.tick(now) }
				inst.proposeAsync()
			}
			ticked = false
			if !braked { adv = nil }
			select {
			case <-stopCh: return
			case <-woke:
			case <-adv:
			case <-t.C: ticked = true
			}
		}
	}(groupId, snOffset)
}

// getOrCreateInstance retorna a instância MultiPaxos já registrada para o SN informado, ou cria
// e registra uma nova (associando segmento, grupo e membros) se ainda não existir. Extraído
// porque runSegment precisa fazer exatamente esse "carrega ou cria" tanto ao acordar por commit
// quanto a cada tick do relógio.
func (o *MultiPaxosOrderer) getOrCreateInstance(sn int32, gid uint32, seg manager.Segment, members []int32) *mpxInstance {
	inst, ok := o.dispatcher.load(sn)
	if !ok || inst == nil {
		n := o.ensureInstance(sn)
		n.setSegment(seg); n.bucketId = gid
		var loaded bool
		if inst, loaded = o.dispatcher.loadOrStore(sn, n); !loaded {
			// Mensagens que chegarem antes ficam na fila até o worker subir.
			n.SetMembers(members)
			n.startWorkers()
			return n
		}
	}
	inst.mu.Lock()
	if inst.bucketId == 0 { inst.bucketId = gid }
	noMembers := len(inst.members) == 0
	inst.mu.Unlock()
	// A instância pode ter nascido em HandleMessage (mensagem de outro nó chegou antes do laço
	// local alcançar este SN), sem membros e com quórum 0: ela nunca fecharia a decisão. Com
	// vários líderes (Simple) isso acontece o tempo todo.
	if noMembers {
		inst.setSegment(seg)
		inst.SetMembers(members)
	}
	return inst
}

// recordGroupCommit atualiza o checkpoint LOCAL deste grupo após um commit bem-sucedido (chamado
// de dentro de o.announce, uma vez por SN comitado). Só se aplica ao modo multicast; no broadcast
// (sem grupos) todo nó já vê o log inteiro e o checkpoint global do Manager funciona normalmente.
// Sem round-trip de rede: o próprio COMMIT do MultiPaxos (maioria de ACCEPTED) já é a prova de
// durabilidade que um checkpoint buscaria confirmar -- válido porque MultiPaxos só tolera falhas
// de parada, não Byzantine. O intervalo é dividido por numGroups pra manter a mesma frequência
// relativa de checkpoints que CheckpointInterval teria num log não particionado em grupos.
func (o *MultiPaxosOrderer) recordGroupCommit(sn int32) {
	if !o.skipHandlerRegistration || o.am == nil { return }
	_, numGroups := o.am.GroupIndex(o.ownedGroupID)
	if numGroups < 1 { numGroups = 1 }
	interval := int32(config.Config.CheckpointInterval) / numGroups
	if interval < 1 { interval = 1 }
	if n := atomic.AddInt32(&o.groupCommitCount, 1); n%interval == 0 {
		atomic.StoreInt32(&o.groupCheckpointSN, sn)
		logger.Info().Uint32("group", o.ownedGroupID).Int32("sn", sn).Msg("New stable checkpoint (per-group).")
	}
}

// GroupCheckpointSN retorna o maior SN deste grupo já confirmado como ponto de checkpoint
// estável nesta réplica. Usado por killSegment no lugar do checkpoint global do Manager.
func (o *MultiPaxosOrderer) GroupCheckpointSN() int32 {
	return atomic.LoadInt32(&o.groupCheckpointSN)
}

func (o *MultiPaxosOrderer) killSegment(seg manager.Segment) {
	lastSN := seg.LastSN()
	timeout := time.After(30 * time.Second)
	for mirlog.GetEntry(lastSN) == nil {
		select {
		case <-timeout: return
		default: time.Sleep(10 * time.Millisecond)
		}
	}
	cpTimeout := time.After(60 * time.Second)
	if o.skipHandlerRegistration {
		// Multicast: checkpoint por grupo (ver recordGroupCommit), não o global do Manager, que
		// nunca estabiliza pra um nó que não é membro de todos os grupos de dados.
		for atomic.LoadInt32(&o.groupCheckpointSN) < seg.LastSN() {
			select {
			case <-time.After(50 * time.Millisecond):
			case <-cpTimeout: return
			}
		}
	} else {
		// Broadcast (MultiPaxos sem grupos): todo nó vê o log inteiro, o checkpoint global do
		// Manager funciona normalmente aqui.
		checkpoints := mirlog.Checkpoints()
		cp := mirlog.GetCheckpoint()
		for cp == nil || cp.Sn < seg.LastSN() {
			select {
			case cp = <-checkpoints:
			case <-cpTimeout: return
			}
		}
	}
	o.instMu.Lock()
	if seg.LastSN() > o.last { atomic.StoreInt32(&o.last, seg.LastSN()) }
	o.instMu.Unlock()
}

func (o *MultiPaxosOrderer) ensureInstance(sn int32) *mpxInstance {
	return newMPXInstance(o, sn, o.announce, o.proposeEvery)
}

// RunSegmentDirect runs a segment immediately without waiting for the segment channel.
// Used for bootstrap to ensure instances are ready before client sends requests.
func (o *MultiPaxosOrderer) RunSegmentDirect(seg manager.Segment) {
	o.runSegment(seg)
}

func (o *MultiPaxosOrderer) Sign(data []byte) ([]byte, error) { return nil, nil }
func (o *MultiPaxosOrderer) CheckSig(data []byte, senderID int32, signature []byte) error { return nil }

func extractGroupID(mpx *pb.MPxMsg) uint32 {
	switch msg := mpx.Type.(type) {
	case *pb.MPxMsg_Prepare:  return msg.Prepare.GetGroupId()
	case *pb.MPxMsg_Promise:  return msg.Promise.GetGroupId()
	case *pb.MPxMsg_Accept:   return msg.Accept.GetGroupId()
	case *pb.MPxMsg_Accepted: return msg.Accepted.GetGroupId()
	case *pb.MPxMsg_Commit:   return msg.Commit.GetGroupId()
	}
	return 0
}
