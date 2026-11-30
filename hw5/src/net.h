#ifndef NET_H
#define NET_H
#define _POSIX_C_SOURCE 200809L
#include <netinet/in.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#define LIMIT 32
#define PEERS 128
#define RX_SIZE 1024
#define TX_SIZE 32768
#define LINE_SIZE 512
#define RETRY_MS 80
#define LEASE_MS 2500
enum { DATA=1, ACK=2, PING=3, PONG=4 };
typedef struct {
    struct sockaddr_in address;
    uint64_t session;
    uint32_t kind, seq;
    size_t len;
    char text[LINE_SIZE];
} Datagram;
typedef struct {
    int fd, bad, closing;
    size_t rx_len, tx_start, tx_len, flight;
    uint32_t sent_seq, received_seq;
    uint64_t session;
    int64_t last_seen, last_sent, last_ping;
    struct sockaddr_in address;
    char rx[RX_SIZE], tx[TX_SIZE];
} Connection;
extern volatile sig_atomic_t interrupted;
int signals_init(void);
int64_t clock_ms(void);
int parse_number(const char *s,int min,int max,int *n);
int nonblocking(int fd);
void connection_init(Connection *c,int fd);
int net_queue(Connection *c,const char *format,...);
int net_flush(Connection *c);
int net_read(Connection *c);
int net_line(Connection *c,char line[LINE_SIZE]);
int udp_receive(int fd,Datagram *d);
int net_packet(Connection *c,const Datagram *d);
int same_address(const struct sockaddr_in *a,const struct sockaddr_in *b);
int udp_bind(const char *host,int port,int *actual_port);
int udp_connect(const char *host,int port);
int write_all(int fd,const char *s,size_t len);
#endif
