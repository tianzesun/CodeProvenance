def a():
    list = []
    x = input()
    y = input()
    for i in range(len(x)):
        if x[i] != y[i]:
            print(x[i] + '' + y[i])
            return
    print('Nenhum')
    return
a()
