def cigarras():
    locais = []
    dic = {}
    a = int(input())
    while a != 0:
        locais.append(a)
        a = int(input())
    for i in range(len(locais) - 1):
        dic[locais[i]] = locais[i + 1]
    inicio = locais[0]
    fim = locais[-1]
    aux = inicio
    print(aux)
    while aux != fim:
        print(dic[aux])
        aux = dic[aux]
cigarras()
