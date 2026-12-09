def caminho():
    lista = []
    stop = False
    while not stop:
        x = input()
        if x == '0':
            stop = True
        elif x in lista:
            lista = lista[:lista.index(x)] + [x]
        else:
            lista.append(x)
    for i in lista:
        print(i)
if __name__ == '__main__':
    caminho()
