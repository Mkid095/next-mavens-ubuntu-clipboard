#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "b64_test_snippet.inc"
static int hexval(char c){ return (c>='0'&&c<='9')?c-'0':(c>='A'&&c<='F')?c-'A'+10:(c>='a'&&c<='f')?c-'a'+10:-1; }
int main(void){
    FILE*f=fopen("b64_vectors.txt","r"); if(!f){printf("no vectors\n");return 1;}
    char b64[16384], hex[65536];
    int fails=0, ncases=0;
    while(fgets(b64,sizeof b64,f)&&fgets(hex,sizeof hex,f)){
        size_t b64len=strlen(b64)-1;
        size_t dlen; unsigned char *d=b64decode(b64,&dlen);
        size_t hx=(strlen(hex)-1)/2;
        unsigned char exp[65536];
        for(size_t i=0;i<hx;i++){int hi=hexval(hex[2*i]),lo=hexval(hex[2*i+1]); exp[i]=(unsigned char)((hi<<4)|lo);}
        if(dlen!=hx || memcmp(d,exp,hx)){
            fails++; printf("MISMATCH b64=%.40s... (dlen=%zu explen=%zu)\n", b64, dlen, hx);
        }
        ncases++;
        free(d);
    }
    fclose(f);
    printf("%s (%d vectors, %d fails)\n", fails?"FAILURES":"ALL PASS", ncases, fails);
    return fails?1:0;
}
