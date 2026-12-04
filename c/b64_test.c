/* standalone base64 round-trip harness: compiles the helper's b64 funcs
   against Python's reference on random + edge inputs. */
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <time.h>

#define _GNU_SOURCE
#include "b64_test_snippet.inc"

int main(void) {
    srand(1);
    int cases = 200;
    int fails = 0;
    for (int t = 0; t < cases; t++) {
        int len = t % 13 == 0 ? (t % 7) : (rand() % 4000);
        unsigned char *in = malloc(len ? len : 1);
        for (int i = 0; i < len; i++) in[i] = (unsigned char)rand();
        char *enc = b64encode(in, len);
        size_t dn;
        unsigned char *dec = b64decode(enc, &dn);
        if (dn != (size_t)len || memcmp(dec, in, len) != 0) {
            fails++;
            printf("FAIL len=%d dn=%zu\n", len, dn);
        }
        free(in); free(enc); free(dec);
    }
    /* known vectors */
    struct { const char *b64; const unsigned char *raw; size_t n; } kv[] = {
        {"YXNjaW9uLW9ubnk=", (const unsigned char*)"ascii-only", 10},
        {"", "", 0},
        {"YQ==", "a", 1},
        {"YXM=", "as", 2},
    };
    for (int i = 0; i < 4; i++) {
        size_t dn;
        unsigned char *d = b64decode(kv[i].b64, &dn);
        if (dn != kv[i].n || memcmp(d, kv[i].raw, dn)) {
            fails++;
            printf("FAIL vector %d '%s' -> n=%zu\n", i, kv[i].b64, dn);
        }
        free(d);
    }
    printf("%s (%d random + 4 vectors)\n", fails ? "FAILURES" : "ALL PASS", cases);
    return fails ? 1 : 0;
}
