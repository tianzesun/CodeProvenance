def probA():
    contar = 0
    nos = input()
    lmin, lmax, cmin, cmax, amin = input().split(' ')
    origem, destino = input().split(' ')
    lmin = int(lmin)
    lmax = int(lmax)
    cmin = int(cmin)
    cmax = int(cmax)
    amin = int(amin)
    origem = int(origem)
    destino = int(origem)
    linha = input()
    while linha != '-1':
        a, b, Clmax, Ccmax, Camax = linha.split(' ')
        a = int(a)
        b = int(b)
        Clmax = int(Clmax)
        Ccmax = int(Ccmax)
        Camax = int(Camax)
        if lmin <= Clmax and cmin <= Ccmax and (amin <= Camax):
            contar = contar + 1
        linha = input()
    print(contar)
probA()
