// Temporary, unprivileged 2A connectivity check. One WireGuard peer, no host routes.
package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"golang.org/x/net/icmp"
	"golang.org/x/net/ipv4"
	"golang.zx2c4.com/wireguard/conn"
	"golang.zx2c4.com/wireguard/device"
	"golang.zx2c4.com/wireguard/tun/netstack"
	"io"
	"log"
	"net"
	"net/netip"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"time"
)

func require(ok bool, label string) {
	if !ok {
		log.Fatal(label)
	}
}
func read(name string) []byte {
	home, err := os.UserHomeDir()
	require(err == nil, "home")
	path := filepath.Join(home, ".local/share/sub2api-2a/private", name)
	info, err := os.Lstat(path)
	require(err == nil && info.Mode().IsRegular() && info.Mode().Perm() == 0600, "private files")
	data, err := os.ReadFile(path)
	require(err == nil, "input")
	return data
}
func key(name string) string {
	raw, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(read(name))))
	require(err == nil && len(raw) == 32, "key format")
	return hex.EncodeToString(raw)
}
func main() {
	https := flag.Bool("https", false, "also connect loopback 18443 to US2 HTTPS after G5 approval")
	lifetime := flag.Duration("duration", 90*time.Minute, "close all listeners at this deadline")
	bindInterface := flag.String("bind-interface", "", "bind the encrypted UDP socket to a named interface")
	mtu := flag.Int("mtu", 1280, "WireGuard tunnel MTU")
	flag.Parse()
	require(*lifetime > 0 && *lifetime <= 26*time.Hour, "invalid lifetime")
	require(*mtu >= 576 && *mtu <= 65535, "invalid MTU")
	if *bindInterface != "" {
		require(os.Setenv("SUB2API_WG_BIND_INTERFACE", *bindInterface) == nil, "bind interface")
	}
	var target struct{ PublicIP, Tunnel, Access string }
	require(json.Unmarshal(read("target.json"), &target) == nil && target.Tunnel == "10.88.0.2" && target.Access == "host-nft-wg-roaming", "target")
	peer := netip.MustParseAddr(target.PublicIP)
	require(peer.Is4() && peer.IsGlobalUnicast() && !peer.IsPrivate(), "endpoint")
	me := netip.MustParseAddr("10.88.0.3")
	us2 := netip.MustParseAddr("10.88.0.2")
	tun, ns, err := netstack.CreateNetTUN([]netip.Addr{me}, nil, *mtu)
	require(err == nil, "tunnel")
	dev := device.NewDevice(tun, conn.NewDefaultBind(), device.NewLogger(device.LogLevelSilent, ""))
	defer dev.Close()

	cfg := fmt.Sprintf("private_key=%s\npublic_key=%s\nendpoint=%s:51820\nallowed_ip=10.88.0.2/32\npersistent_keepalive_interval=25\n", key("mac.key"), key("server.pub"), peer)
	require(dev.IpcSet(cfg) == nil && dev.Up() == nil, "WireGuard startup")
	for i := 0; i < 30; i++ {
		report, _ := dev.IpcGet()
		if strings.Contains(report, "last_handshake_time_sec=") && !strings.Contains(report, "last_handshake_time_sec=0\n") {
			fmt.Println("Authenticated handshake")
			break
		}
		time.Sleep(500 * time.Millisecond)
		if i == 29 {
			log.Fatal("handshake timeout")
		}
	}
	ping, err := ns.DialPingAddr(me, us2)
	require(err == nil, "ICMP socket")
	defer ping.Close()
	for _, size := range []int{32, *mtu - 28} {
		ok := 0
		for i := 1; i <= 10; i++ {
			body := bytes.Repeat([]byte{byte(i)}, size)
			req := icmp.Message{Type: ipv4.ICMPTypeEcho, Body: &icmp.Echo{ID: 45, Seq: i, Data: body}}
			raw, err := req.Marshal(nil)
			require(err == nil, "echo")
			_, err = ping.Write(raw)
			require(err == nil, "write")
			ping.SetReadDeadline(time.Now().Add(3 * time.Second))
			reply := make([]byte, 1500)
			n, err := ping.Read(reply)
			if err == nil {
				m, err := icmp.ParseMessage(1, reply[:n])
				require(err == nil && m.Type == ipv4.ICMPTypeEchoReply, "echo response")
				b, valid := m.Body.(*icmp.Echo)
				require(valid && b.Seq == i && bytes.Equal(body, b.Data), "echo bytes")
				ok++
			} else if e, valid := err.(net.Error); !valid || !e.Timeout() {
				log.Fatal("ICMP read failure")
			}
			time.Sleep(750 * time.Millisecond)
		}
		fmt.Printf("WireGuard ICMP payload=%d matched=%d/10\n", size, ok)
		// The host key, TLS, UID and data-integrity checks still gate management.
		// A late or lost packet is evidence, not a throughput requirement.
		require(ok > 0, "no authenticated echo at this size")
	}
	// Fixed loopback endpoints only. SSH host-key pinning and TLS authentication remain mandatory.
	ports := [][2]int{{22882, 22}, {16443, 6443}}
	if *https {
		ports = append(ports, [2]int{18443, 443})
	}
	for _, pair := range ports {
		listener, err := net.Listen("tcp4", fmt.Sprintf("127.0.0.1:%d", pair[0]))
		require(err == nil, "local endpoint unavailable")
		defer listener.Close()
		dest := netip.AddrPortFrom(us2, uint16(pair[1]))
		go func() {
			for {
				local, e := listener.Accept()
				if e != nil {
					return
				}
				go func() {
					defer local.Close()
					ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
					defer cancel()
					remote, e := ns.DialContextTCPAddrPort(ctx, dest)
					if e != nil {
						return
					}
					defer remote.Close()
					go func() { io.Copy(remote, local); remote.CloseWrite() }()
					io.Copy(local, remote)
				}()
			}
		}()
	}
	fmt.Println("US2 SSH and Kubernetes client ready on Mac loopback only")
	done := make(chan os.Signal, 1)
	signal.Notify(done, os.Interrupt)
	select {
	case <-done:
	case <-time.After(*lifetime):
	}
}
