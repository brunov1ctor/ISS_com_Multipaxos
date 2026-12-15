// Copyright 2022 IBM Corp. All Rights Reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package discovery

import (
	"bufio"
	"net"
	"os"
	"strconv"
	"strings"
	"sync"

	pb "github.com/brunov1ctor/ISS_com_Multipaxos/mirbft/protobufs"
	logger "github.com/rs/zerolog/log"
	"google.golang.org/grpc"
)

// Represents a slave as seen by the master (server).
type slave struct {
	SlaveID      int32
	Status       int32                  // Status reported by the slave in a NextCommand request. -1 before the first request.
	CommandQueue chan *pb.MasterCommand // Commands to be sent to the slave.
	Tag          string                 // Tag inherent to the slave (specified by the user when starting the slave, not assigned by master).
	lastAckedCmd int32                  // Last command ID this slave has acked to the responseWG. Atomic. Prevents double-Done().
}

// Represents a discovery server and saves all its state.
type DiscoveryServer struct {
	pb.UnimplementedDiscoveryServer

	// Fields related to peer discovery.
	peers                sync.Map           // Peer identities are added here as peers register.
	peerIdentities       []*pb.NodeIdentity // Used to include in responses to requests. Populated when all peers call RegisterPeer.
	TBLSPublicKey        []byte             // Public key of the BLS threshold cryptosystem
	TBLSPrivateKeyShares [][]byte           // Privte key shares of the BLS threshold cryptosystem
	peerWg               sync.WaitGroup     // Used to wait for all peers to be ready to receive the membership list.
	syncWg               sync.WaitGroup     // Used to wait for all peers to connect to each other.
	doOnce               sync.Once          // Used to generate response that is sent to all peers.
	keyGenOnce           sync.Once          // Used to generate the keys for the BLS threshold cryptosystem once, to be included in the response sent to all peers.

	// ✅ Deterministic ID mapping from instance-info
	ipToIDMap map[string]int32 // Maps IP address to fixed peer ID

	// Fields related to master and slaves.
	slaves sync.Map // Maps slave IDs to slaves. Used as map[int32]*slave

	// Channel with peer IDs that will be distributed to peers as they are being discovered.
	// We use a channel instead of a simple counter variable, as IDs may be issued concurrently.
	// The channel is not buffered and a background thread generates peerIDs on demand (see DistributeIDs()).
	peerIDs   chan int32
	clientIDs chan int32 // Same as peerIDs, but for clients.
	slaveIDs  chan int32 // Same as peerIDs, but for slaves.
	cmdIDs    chan int32 // Same as peerIDs, but for master commands.

	// Next ID to be pushed into its respective channel.
	nextPeerID   int32
	nextClientID int32
	nextSlaveID  int32
	nextCmdID    int32

	// When a value is pushed to this channel, the peerIDs and clientIDs are reset to 0.
	idResetChan chan struct{}

	// Channel indicating whether the ID distributor thread should stop.
	// Pushing a value to this channel stops the ID distributor thread.
	stopIDDistributor chan struct{}

	// Protects shared mutable state accessed by multiple RPC goroutines.
	// In particular: peerIdentities and reset operations.
	mu sync.Mutex

	// When issuing a master command, this variable can be set to pointer to an actual WaitGroup.
	// What WG will be initialized to the number of slaves to which the command is sent.
	// When a slave executes that command and asks for the next one (referencing the executed commands ID in the
	// status message), this WG is decremented.
	// Used to make the master wait until slaves execute a command.
	responseWG *sync.WaitGroup

	// If responseWG is not nil, this must hold the ID of the command the execution of which the master is waiting for.
	waitingForCmd int32

	// If the master is waiting for a command to finish,
	// this variable stores the maximum exit status of all the responses to that command.
	// This is used with "exec-wait" to detect if a timeout occurred.
	maxCommandExitStatus int32

	// Stores the last signal sent via exec-signal, PER TAG (e.g. "peers", "1client").
	// exec-wait skips blocking for a given tag if the last signal sent to THAT SAME tag
	// was SIGKILL, since SIGKILL may disrupt slave gRPC connections making confirmations
	// impossible. Must be scoped per tag: a SIGKILL sent to "peers" must not affect the
	// "1client" tag's exec-wait (they are different processes on different slaves), and
	// must be reset on discover-reset so it does not leak into the next experiment.
	lastSignalSent map[string]string
}

// Creates and initializes a new instance of a discovery server.
func NewDiscoveryServer() *DiscoveryServer {
	ds := DiscoveryServer{}

	// Initialize ID distributor channels (need to be unbuffered).
	ds.peerIDs = make(chan int32)
	ds.clientIDs = make(chan int32)
	ds.slaveIDs = make(chan int32)
	ds.cmdIDs = make(chan int32)
	ds.idResetChan = make(chan struct{})
	ds.stopIDDistributor = make(chan struct{})

	// Initially not waiting for any command.
	ds.waitingForCmd = -1
	ds.maxCommandExitStatus = 0
	ds.lastSignalSent = make(map[string]string)

	// ✅ Initialize IP to ID map (will be populated from instance-info)
	ds.ipToIDMap = make(map[string]int32)

	// NOTE: The peerIdentities list is allocated in collectPeerIdentities.

	return &ds
}

// Runs the discovery server.
// Meant to be run as a separate goroutine.
// Calls Done() on the wg argument when finished. (Used for synchronization)
func RunDiscoveryServer(port string, grpcServer *grpc.Server, discoveryImpl *DiscoveryServer, wg *sync.WaitGroup) {

	// Start ID distributor thread.
	go discoveryImpl.DistributeIDs()
	defer discoveryImpl.StopIDDistribution()

	// Start listening on the network.
	conn, err := net.Listen("tcp", ":"+port)
	if err != nil {
		logger.Fatal().Err(err).Msg("Failed to listen on port " + port)
	}

	// Register the discovery server implementation with the GRPC server
	pb.RegisterDiscoveryServer(grpcServer, discoveryImpl)

	// Run GRPC server.
	logger.Info().Str("port", port).Msg("Starting server.")
	err = grpcServer.Serve(conn)
	if err != nil {
		logger.Fatal().Err(err).Msg("Failed to run discovery server.")
	}

	logger.Info().Msg("Discovery server stopped.")
	wg.Done()
}

// Background goroutine generating IDs on demand.
func (ds *DiscoveryServer) DistributeIDs() {

loop:
	for {
		select {
		case ds.peerIDs <- ds.nextPeerID:
			ds.nextPeerID++
		case ds.clientIDs <- ds.nextClientID:
			ds.nextClientID++
		case ds.slaveIDs <- ds.nextSlaveID:
			ds.nextSlaveID++
		case ds.cmdIDs <- ds.nextCmdID:
			ds.nextCmdID++
		case <-ds.idResetChan:
			ds.nextPeerID = 0
			ds.nextClientID = 0
		case <-ds.stopIDDistributor:
			break loop
		}
	}
}

func (ds *DiscoveryServer) StopIDDistribution() {
	// StopIDDistribution may be called more than once in some deployments.
	// Closing an already closed channel panics; swallow that to make it idempotent.
	defer func() { _ = recover() }()
	close(ds.stopIDDistributor)
}

// Resets part of the server's state that deals with Peers and Clients.
// In particular:
// - ID distributor for peers
// - ID distributor for clients
// - WaitGroups used for synchronizing peers at startup.
// The numPeers parameter signifies the number of peers to wait for after the reset.
// The WaitGroup in initialized to numPeers.
// No ID assignment must be concurrent with resetPC().
func (ds *DiscoveryServer) resetPC(numPeers int) {

	// Reset peer and client ID counters.
	ds.idResetChan <- struct{}{}

	// Reset data structures holding peer information, as well as synchronization objects used for replying
	ds.peers = sync.Map{} // TODO: Technically this may cause a race condition with accessing the map. Fix it!
	ds.mu.Lock()
	ds.peerIdentities = nil
	ds.mu.Unlock()
	ds.peerWg = sync.WaitGroup{}
	ds.peerWg.Add(numPeers)
	ds.syncWg = sync.WaitGroup{}
	ds.syncWg.Add(numPeers)
	ds.doOnce = sync.Once{}
	ds.keyGenOnce = sync.Once{}

	// Novo experimento começando: nenhum sinal foi enviado a nenhuma tag
	// ainda. Sem isto, um SIGKILL do experimento anterior (ex.: "peers")
	// permaneceria marcado para sempre e faria o exec-wait de QUALQUER
	// tag (inclusive "1client", que nunca recebeu SIGKILL algum) pular o
	// bloqueio de espera em todos os experimentos seguintes.
	ds.lastSignalSent = make(map[string]string)
}


// LoadIPToIDMapping loads deterministic IP to ID mapping from instance-info file
// Format: each line is "node-X publicIP privateIP role tag"
// ID is extracted from node name (node-0 -> ID 0, node-1 -> ID 1, etc.)
func (ds *DiscoveryServer) LoadIPToIDMapping(instanceInfoPath string) error {
	file, err := os.Open(instanceInfoPath)
	if err != nil {
		return err
	}
	defer file.Close()

	scanner := bufio.NewScanner(file)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		parts := strings.Fields(line)
		if len(parts) < 3 {
			continue
		}
		// parts[0] = node-X, parts[1] = publicIP, parts[2] = privateIP
		nodeName := parts[0]
		publicIP := parts[1]
		
		// Extract ID from node name (node-0 -> 0, node-1 -> 1, etc.)
		if !strings.HasPrefix(nodeName, "node-") {
			continue
		}
		idStr := strings.TrimPrefix(nodeName, "node-")
		id, err := strconv.ParseInt(idStr, 10, 32)
		if err != nil {
			logger.Warn().Str("line", line).Msg("Invalid node name in instance-info")
			continue
		}
		
		// Skip node-0 (master), only map peers (node-1, node-2, etc.)
		// Peer IDs start from 0, so node-1 -> ID 0, node-2 -> ID 1, etc.
		if id > 0 {
			peerID := int32(id - 1)
			ds.ipToIDMap[publicIP] = peerID
			logger.Info().Int32("peerID", peerID).Str("ip", publicIP).Str("node", nodeName).Msg("Loaded IP to ID mapping")
		}
	}
	return scanner.Err()
}
