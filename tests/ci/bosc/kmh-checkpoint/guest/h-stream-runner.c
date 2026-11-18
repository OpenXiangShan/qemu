#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <sys/ptrace.h>
#include <sys/wait.h>
#include <sys/reboot.h>
int main(void) {
 setvbuf(stdout, NULL, _IONBF, 0);
 setenv("OMP_NUM_THREADS", "1", 1);
 pid_t p=fork(); if(p<0) return 2;
 if(!p) { if(ptrace(PTRACE_TRACEME,0,0,0)) _exit(3); execl("/stream","/stream",NULL); _exit(4); }
 int s; if(waitpid(p,&s,0)!=p || !WIFSTOPPED(s)) return 5;
 char path[64],buf[4096]; snprintf(path,sizeof(path),"/proc/%d/maps",p);
 FILE *fp=fopen(path,"r"); if(!fp) return 6;
 printf("STREAM_EXEC_READY pid=%d OMP_NUM_THREADS=1\n",p);
 while(fgets(buf,sizeof(buf),fp)) fputs(buf,stdout); fclose(fp);
 if(ptrace(PTRACE_DETACH,p,0,0)) return 7;
 if(waitpid(p,&s,0)!=p || !WIFEXITED(s)) return 8;
 printf("STREAM_EXIT pid=%d code=%d\n",p,WEXITSTATUS(s));
 if (WEXITSTATUS(s)) return WEXITSTATUS(s);
 puts("H_STREAM_GUEST_PASS"); sync(); reboot(RB_POWER_OFF);
 return 9;
}
