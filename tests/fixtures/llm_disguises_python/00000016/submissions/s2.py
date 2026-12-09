def sopa():
    a = input()
    b = input()
    tam = min(len(a), len(b))
    for i in range(tam):
        if a[i] != b[i]:
            return [a[i], b[i]]
    return 1
x = sopa()
c = ''
if x == 1:
    print('Nenhum')
else:
    print(x[0] + x[1])
