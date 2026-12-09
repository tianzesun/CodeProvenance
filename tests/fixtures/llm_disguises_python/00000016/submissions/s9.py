def teste():
    lista1 = str(input())
    lista2 = str(input())
    i = 0
    if len(lista1) <= len(lista2):
        x = len(lista1)
    else:
        x = len(lista2)
    while i < x:
        if lista1[i] != lista2[i]:
            resp = str(lista1[i]) + str(lista2[i])
            print(resp)
            return
        i += 1
    print('Nenhum')
teste()
