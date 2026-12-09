def A():
    n_locais = input().split()
    lista = input().split()
    lmin = int(lista[0])
    lmax = int(lista[1])
    cmin = int(lista[2])
    cmax = int(lista[3])
    amin = int(lista[4])
    lista2 = input().split()
    inicio = lista2[0]
    fim = lista2[1]
    n_p = 0
    x = [int(i) for i in input().split()]
    while int(x[0]) != -1:
        if int(x[0]) == -1:
            break
        if int(x[2]) >= lmin:
            if int(x[3]) >= cmin:
                if int(x[4]) >= amin:
                    n_p += 1
        x = input().split()
    print(n_p)
    return
A()
