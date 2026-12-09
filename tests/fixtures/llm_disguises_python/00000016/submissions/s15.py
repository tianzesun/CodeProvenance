def letras():
    prim = input()
    seg = input()
    a = len(prim)
    b = len(seg)
    if a > 20 or b > 20:
        return None
    if prim[0] != seg[0]:
        c = str(prim[0])
        d = str(seg[0])
        fg = c + d
        print(fg)
        return None
    if a >= b:
        for i in range(b):
            if prim[i] != seg[i]:
                e = str(prim[i])
                f = str(seg[i])
                wq = e + f
                print(wq)
                return None
    if b > a:
        for j in range(a):
            if prim[j] != seg[j]:
                g = str(prim[j])
                h = str(seg[j])
                qw = g + h
                print(qw)
                return None
    if a < b:
        for k in range(a):
            if prim[k] == seg[k]:
                w = True
        if w:
            print('Nenhum')
    else:
        print('Nenhum')
letras()
