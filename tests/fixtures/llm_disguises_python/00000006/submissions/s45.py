def cigarras_tontas():
    valor = int(input())
    lista = []
    while valor != 0 and valor < 10000:
        if valor not in lista:
            lista.append(valor)
        else:
            for i in range(len(lista)):
                if lista[i] == valor:
                    break
            i = i + 1
            del lista[i:len(lista)]
        valor = int(input())
    for i in range(len(lista)):
        if len(lista) > 30:
            break
        else:
            print(lista[i])
cigarras_tontas()
