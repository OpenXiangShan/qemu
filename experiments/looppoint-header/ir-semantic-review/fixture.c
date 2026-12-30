extern void wait_fn(int *);
extern int query(void);
void example(double *out, const double *input, int n, volatile int *flag)
{
    int i;
    for (i = 0; i < n; ++i)
        out[i] = input[i] * 2.0;
    while (*flag == 0) {
    }
    while (query())
        wait_fn((int *)flag);
}

typedef int vector2 __attribute__((vector_size(8)));
void vector_result(vector2 *out, int x, int y)
{
    *out = (vector2){x + 1, y - 1};
}
