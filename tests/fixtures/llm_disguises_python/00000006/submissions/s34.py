def C():
    locais = []
    a = 1
    while a != 0:
        a = int(input())
        if a != 0:
            locais.append(a)
    size = len(locais)
    x = dict([(locais[i], locais[i + 1]) for i in range(size - 1)])
    init = locais[0]
    end = locais[len(locais) - 1]
    aux = init
    print(aux)
    while aux != end:
        print(x[aux])
        aux = x[aux]
C()
