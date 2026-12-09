def A():
    palavra1 = input()
    palavra2 = input()
    out = 'Nenhum'
    for i in range(len(palavra1)):
        if palavra1[i] != palavra2[i]:
            out = palavra1[i] + palavra2[i]
            break
    print(out)
A()
