#include "net.h"
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

volatile sig_atomic_t interrupted;
static void handler(int sig){interrupted=sig;}
int signals_init(void){
    struct sigaction action={.sa_handler=handler};
    sigemptyset(&action.sa_mask);
    if(sigaction(SIGINT,&action,NULL)||sigaction(SIGTERM,&action,NULL))return -1;
    action.sa_handler=SIG_IGN;
    return sigaction(SIGPIPE,&action,NULL);
}
int64_t clock_ms(void){
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC,&ts);
    return (int64_t)ts.tv_sec*1000+ts.tv_nsec/1000000;
}
int parse_number(const char *s,int min,int max,int *n){
    char *end;errno=0;long v=strtol(s,&end,10);
    if(errno||end==s||*end||v<min||v>max)return 0;
    *n=(int)v;return 1;
}
int nonblocking(int fd){
    int flags=fcntl(fd,F_GETFL);
    return flags<0?-1:fcntl(fd,F_SETFL,flags|O_NONBLOCK);
}
int same_address(const struct sockaddr_in *a,const struct sockaddr_in *b){
    return a->sin_family==b->sin_family&&a->sin_port==b->sin_port&&
           a->sin_addr.s_addr==b->sin_addr.s_addr;
}
void connection_init(Connection *c,int fd){
    memset(c,0,sizeof *c);c->fd=fd;c->last_seen=clock_ms();
    if(fd<0)return;
    socklen_t len=sizeof c->address;
    if(!getpeername(fd,(struct sockaddr *)&c->address,&len)){
        // A fresh incarnation distinguishes restarted clients and old datagrams.
        ssize_t n=getrandom(&c->session,sizeof c->session,0);
        if(n!=(ssize_t)sizeof c->session||!c->session)c->bad=1;
    }
}
static void put32(unsigned char *dst,uint32_t v){
    v=htonl(v);memcpy(dst,&v,4);
}
static uint32_t get32(const unsigned char *src){
    uint32_t v;memcpy(&v,src,4);return ntohl(v);
}
// Header: magic(4), session high/low(8), kind(4), sequence(4).
// Explicit byte order avoids padding, endianness and pointer dependencies.
static int packet_send(Connection *c,uint32_t kind,uint32_t seq,const char *text,size_t len){
    unsigned char bytes[20+LINE_SIZE];
    memcpy(bytes,"EXU5",4);
    put32(bytes+4,(uint32_t)(c->session>>32));
    put32(bytes+8,(uint32_t)c->session);
    put32(bytes+12,kind);put32(bytes+16,seq);
    if(len)memcpy(bytes+20,text,len);
    ssize_t n;
    do{n=sendto(c->fd,bytes,20+len,MSG_NOSIGNAL,(struct sockaddr *)&c->address,sizeof c->address);}
    while(n<0&&errno==EINTR&&!interrupted);
    if(n<0&&(errno==EAGAIN||errno==EWOULDBLOCK||errno==EINTR))return 0;
    if(n!=(ssize_t)(20+len)){c->bad=1;return -1;}
    return 1;
}
int udp_receive(int fd,Datagram *d){
    unsigned char bytes[20+LINE_SIZE];
    struct iovec io={.iov_base=bytes,.iov_len=sizeof bytes};
    struct msghdr msg={.msg_name=&d->address,.msg_namelen=sizeof d->address,.msg_iov=&io,.msg_iovlen=1};
    ssize_t n=recvmsg(fd,&msg,MSG_DONTWAIT);
    if(n<0&&(errno==EAGAIN||errno==EWOULDBLOCK||errno==EINTR))return 0;
    if(n<0)return -1;
    if((msg.msg_flags&MSG_TRUNC)||n<20||memcmp(bytes,"EXU5",4))return 0;
    d->session=((uint64_t)get32(bytes+4)<<32)|get32(bytes+8);
    d->kind=get32(bytes+12);d->seq=get32(bytes+16);d->len=(size_t)n-20;
    if(!d->session||d->kind<DATA||d->kind>PONG)return 0;
    if(d->kind==DATA){
        if(!d->seq||!d->len||d->len>=LINE_SIZE||bytes[n-1]!='\n'||
           memchr(bytes+20,0,d->len)||memchr(bytes+20,'\n',d->len-1))return 0;
        memcpy(d->text,bytes+20,d->len);d->text[d->len]=0;
    }else if(d->len)return 0;
    return 1;
}
int net_packet(Connection *c,const Datagram *d){
    if(d->session!=c->session||!same_address(&c->address,&d->address))return 0;
    c->last_seen=clock_ms();
    if(d->kind==PING){packet_send(c,PONG,0,NULL,0);return 0;}
    if(d->kind==PONG)return 0;
    if(d->kind==ACK){
        if(c->flight&&d->seq==c->sent_seq){
            memmove(c->tx,c->tx+c->flight,c->tx_len-c->flight);
            c->tx_len-=c->flight;c->flight=0;c->last_sent=0;
        }
        return 0;
    }
    if(d->seq==c->received_seq+1 && c->received_seq<UINT32_MAX){
        if(c->rx_len+d->len>RX_SIZE)return 0;
        memcpy(c->rx+c->rx_len,d->text,d->len);c->rx_len+=d->len;
        c->received_seq=d->seq;
        packet_send(c,ACK,d->seq,NULL,0);
        return 1;
    }
    // Duplicate DATA is acknowledged again but never delivered a second time.
    if(d->seq<=c->received_seq)packet_send(c,ACK,d->seq,NULL,0);
    return 0;
}
int net_queue(Connection *c,const char *format,...){
    if(c->bad||c->fd<0)return -1;
    va_list args;va_start(args,format);
    int n=vsnprintf(c->tx+c->tx_len,TX_SIZE-c->tx_len,format,args);
    va_end(args);
    if(n<0||(size_t)n>=TX_SIZE-c->tx_len){c->bad=1;return -1;}
    c->tx_len+=(size_t)n;return 0;
}
int net_flush(Connection *c){
    if(c->bad)return -1;
    int64_t now=clock_ms();
    if(now-c->last_seen>LEASE_MS){c->bad=1;return -1;}
    if(now-c->last_ping>=300){
        if(packet_send(c,PING,0,NULL,0)<0)return -1;
        c->last_ping=now;
    }
    if(!c->tx_len)return 0;
    if(!c->flight){
        char *end=memchr(c->tx,'\n',c->tx_len);
        if(!end||(size_t)(end-c->tx)+1>=LINE_SIZE||c->sent_seq==UINT32_MAX){c->bad=1;return -1;}
        c->flight=(size_t)(end-c->tx)+1;++c->sent_seq;
    }
    if(!c->last_sent||now-c->last_sent>=RETRY_MS){
        int sent=packet_send(c,DATA,c->sent_seq,c->tx,c->flight);
        if(sent<0)return -1;
        if(sent)c->last_sent=now;
    }
    return 0;
}
int net_read(Connection *c){
    Datagram d;
    int rc=udp_receive(c->fd,&d);
    return rc>0?net_packet(c,&d):rc;
}
int net_line(Connection *c,char line[LINE_SIZE]){
    char *end=memchr(c->rx,'\n',c->rx_len);
    if(!end)return 0;
    size_t n=(size_t)(end-c->rx);
    if(n>=LINE_SIZE)return -1;
    memcpy(line,c->rx,n);line[n]=0;
    memmove(c->rx,end+1,c->rx_len-n-1);c->rx_len-=n+1;
    return 1;
}
static int address(const char *host,int port,struct sockaddr_in *addr){
    memset(addr,0,sizeof *addr);addr->sin_family=AF_INET;addr->sin_port=htons((uint16_t)port);
    if(inet_pton(AF_INET,host,&addr->sin_addr)!=1){errno=EINVAL;return -1;}
    return 0;
}
int udp_bind(const char *host,int port,int *actual_port){
    struct sockaddr_in addr;if(address(host,port,&addr))return -1;
    int fd=socket(AF_INET,SOCK_DGRAM,0);if(fd<0)return -1;
    if(nonblocking(fd)||bind(fd,(struct sockaddr *)&addr,sizeof addr))goto error;
    socklen_t len=sizeof addr;
    if(getsockname(fd,(struct sockaddr *)&addr,&len))goto error;
    *actual_port=ntohs(addr.sin_port);return fd;
error:{int saved=errno;close(fd);errno=saved;return -1;}
}
int udp_connect(const char *host,int port){
    struct sockaddr_in addr;if(address(host,port,&addr))return -1;
    int fd=socket(AF_INET,SOCK_DGRAM,0);if(fd<0)return -1;
    if(nonblocking(fd)||connect(fd,(struct sockaddr *)&addr,sizeof addr)){int e=errno;close(fd);errno=e;return -1;}
    return fd;
}
int write_all(int fd,const char *s,size_t len){
    while(len){
        ssize_t n=write(fd,s,len);
        if(n<0&&errno==EINTR)continue;
        if(n<=0)return -1;
        s+=n;len-=(size_t)n;
    }
    return 0;
}
