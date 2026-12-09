def sopa():
    x = input()
    y = input()
    a = ''
    for i in range(len(x)):
        if x[i] != y[i]:
            print(str(x[i]) + str(y[i]))
            return
    print('Nenhum')
sopa()
