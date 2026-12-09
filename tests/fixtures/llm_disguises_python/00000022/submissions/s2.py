def A():
    nl = input()
    total = 0
    negado = 0
    [lmin, lmax, cmin, cmax, alt] = map(int, input().split())
    od = input()
    info = input()
    while info != '-1':
        total += 1
        [o, f, lm, cm, am] = map(int, info.split())
        if lmin > lm:
            negado += 1
        elif cmin > cm:
            negado += 1
        elif alt > am:
            negado += 1
        info = input()
    print(total - negado)
A()
